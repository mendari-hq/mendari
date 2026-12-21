# SPDX-License-Identifier: Apache-2.0
"""The registry: namespaces, publisher keys, immutable signed agent versions, and search.

- **Namespaces** are owned by publishers. Each has a publisher type (community, verified,
  institutional) that the registry's reviewers set after verification; an agent's own
  `publisher.type` is only what it claims. Each namespace registers Ed25519 public keys.
- **Publishing** (`PUT /v1/agents/{ns}/{name}/{version}`, with a namespace's owned token) accepts an
  archive only if:
  - its signature verifies with one of the namespace's keys;
  - its manifest names this agent and version;
  - none of its files holds a case `mendari feedback export` or `mendari bulk dataset` wrote
    (`archive.refuse_site_cases`: a site's cases, which a client refuses to archive, and which
    a client that did not look still cannot publish);
  - it extracts to an agent that loads with the signed digest, on the engine its pullers run
    (`origin="hub"`: RE2, the caps and the schema keyword list unless it is a bundled agent of
    the registry's own release, ADR-0009);
  - that version does not exist yet;
  - the token that sent it and the key that signed it are still live as it is written (read
    again under the write lock: one revoked while the archive was checked publishes nothing).

  Versions are immutable.
- **What a version shows** (ADR-0012): only what the registry checked or rendered itself,
  in two groups. `checked`: the signing key, the archive's SHA-256, the agent digest, the engine
  it was checked on, the card (rendered here from the files the digest covers, never the
  uploaded one) and the review status. `claimed`: what the publisher says (its name and type,
  the risk level it declares, the licence and summary). An uploaded card, benchmark or
  leaderboard is never shown: it stays in the signed archive, unread.
- **Reads** (no token): agents, versions, archives, namespaces and their keys, and search, of
  every listed namespace (see Claims).
- **The chain.** Every write appends a hash-chained event in the same transaction
  (`hub_events`: namespaces, claims, publisher types, tokens, keys, publishes, site reports,
  reviews), and `RegistryStore.verify` (`mendari registry verify`) checks the chain and that
  every row it covers is named by its event. The chain is unkeyed, so with a signing key the
  registry signs its head for a day (`hub/checkpoint.py`, `RegistryStore.checkpoint`, `mendari
  registry checkpoint`): kept outside the database, the statement shows a chain rewritten from
  before it (`verify(head=…)`). Nothing of it is stored here.
- **Public statements** (log spec §10.6). `agent.submitted`, `agent.recalled` and `agent.deleted`
  keep the private record. A listed version also gets a minimal `agent.published` statement and,
  on recall or deletion, one `agent.yanked` statement. Opening the log and approving a namespace
  check the original records before issuing any statements (`hub/publications.py`).
- **Reviews.** A registry reviewer records the risk level a version's review found (under the
  engine, at `/api/registry/review/...`; otherwise the operator's `mendari registry review`);
  until then the version's risk level is shown as declared by the publisher.
- **Recalls** (`hub/yank.py`). A version is yanked by a signed `mendari.yank/1` record (the
  publisher's, signed with a namespace key, or the registry's, signed with its own key): it
  leaves the latest version, search and the namespace's list, and is still served by exact
  version with the record. A reviewer or the operator may delete a version, with a reason: its
  archive's bytes are removed (no version still needing them), its row and a tombstone are kept,
  and it is never served or published again. Both are chained.
- **Limits and headers** (LP-18f). Every request counts against a rate in the registry's own
  database (`Limiter`, `MENDARI_REGISTRY_RATE_LIMITS`: `on` unless set, `log` or `off`, then
  overrides such as `registry_write=240/h:40`): reads per address, writes per namespace (or
  address), site reports per namespace. A refused one is `429` with `Retry-After`, before its body
  is read. Every answer carries the security headers, a CSP that loads nothing
  (`default-src 'none'; frame-ancestors 'none'`), `Cache-Control: no-store`, and HSTS but on
  this machine. One answer sets three of them otherwise (`BADGE_HEADERS`): an agent's
  evaluation badge, an image a README on any site shows.
- **An agent's evaluation, in public** (`hub/evaluation_page.py`, `hub/badge.py`). What its
  publisher's signed evaluations say of its newest version, each record checked again as it is
  read: `GET /v1/agents/{ns}/{name}/evaluation` (what the Agent Hub's evaluation page shows:
  the configurations compared, what is not shown and why) and `.../badge.svg` (the same in one
  line, words and whole numbers only). `GET .../{version}/evaluations/{id}` serves one signed
  record as stored, for anyone to check.
- **Claims** (LP-19c). An organization claims a namespace (`RegistryStore.claim`): the claim is
  its link to the namespace, and it is `pending` until a reviewer approves or refuses it, once
  there is a published version to look at. Until it is approved the publisher works as usual
  and nothing of the namespace is served to anyone else: every read takes a `Viewer`, and to the
  public a pending or refused namespace answers exactly as one that does not exist. A namespace
  with no claim (`create_namespace`, the store's own) is listed.
- **Counter-signature** (LP-19i, `hub/acceptance.py`). With a signing key
  (`MENDARI_REGISTRY_SIGNING_KEY`) the registry signs a `mendari.registry-acceptance/1` record
  for each version when it becomes listed: at publish in a listed namespace, or at approval for
  the versions published while the claim was pending. Never for a refused namespace, and never
  without the key. It is served as `checked.accepted` (null: none), chained `agent.accepted`,
  and `RegistryStore.countersign` (`mendari registry countersign`) signs the listed versions
  that have none. A version written straight into the database has none, and a client that
  trusts the registry's key refuses it.
- **Who writes** (LP-19g). Over this app, only a namespace's own publisher, with an owned token
  (`mint_token`: an organization, an owner, an expiry, revocable): it adds keys, publishes,
  recalls with a record it signed, and shares site reports. Tokens are random, shown once, and
  stored as SHA-256. There is no shared administrator token:
  claims, publisher types, reviews, the registry's recalls and deletions are a reviewer's
  (under the engine) or the operator's commands on the database (`mendari registry ...`).

Storage is the shared database layer (`core/db.py`): SQLite locally, Postgres deployed. Archives
are small (an agent is a few MB), so they live in the database.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import tempfile
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal, TypeVar, cast

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, ValidationError, field_validator
from pydantic_core import from_json, to_json
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware

from mendari import __version__, log_format, settings
from mendari.core import clock, idempotency
from mendari.core.agent import Agent, nul_byte_files, nul_byte_problem, without_folder
from mendari.core.audit import (
    GENESIS,
    _canonical,
    _chain_hash,
)
from mendari.core.db import (
    AfterDDL,
    Backend,
    Baseline,
    Delete,
    Initial,
    Insert,
    Session,
    Update,
    Write,
    connect,
    keep_head,
    keeping,
    read_back,
    repeatable,
)
from mendari.core.db import chain_head as read_chain_head
from mendari.core.https_only import is_local_host
from mendari.core.log import ENGINE, REGISTRY, identity
from mendari.core.log.heads import verifier_key
from mendari.core.rate_buckets import SCHEMA as RATE_SCHEMA
from mendari.core.rate_buckets import RateBuckets
from mendari.core.registry import precedence
from mendari.core.telemetry import FASTAPI_ARGUMENTS
from mendari.core.text import unshown
from mendari.errors import (
    HubError,
    MendariError,
    StoreBusy,
    Unavailable,
    WriterFenced,
    WritesRefused,
)
from mendari.evals import figures
from mendari.evals.share import JOINERS, SiteReportV1, composite_members, where
from mendari.hub import (
    acceptance,
    admin_approval,
    admin_history,
    admin_keys,
    archive,
    evaluation_page,
    publications,
    regression,
    site_evidence,
    site_signing,
    yank,
)
from mendari.hub import badge as evaluation_badge
from mendari.hub import checkpoint as chain_checkpoint
from mendari.hub import evaluations as publisher_evaluations
from mendari.hub import site_reports as site_report_store
from mendari.hub import sites as site_store
from mendari.hub.opening import Found, Opening, found_in, laid
from mendari.hub.paging import pages
from mendari.hub.publications import NAME as _NAME
from mendari.hub.publications import VERSION as _VERSION
from mendari.hub.publications import row_sha as _row_sha
from mendari.server.app import HSTS, SECURITY_HEADERS
from mendari.server.auth import path_is_whole
from mendari.server.errors import answered, log_busy, retry_headers
from mendari.server.guard import BODY_FLOOR_BYTES_PER_S, BodyCap
from mendari.server.limits import Limiter, LimitSettings, Rate, client_ip, parse_rate

logger = logging.getLogger("mendari.registry")
PublisherType = Literal["community", "verified", "institutional"]
# What the registry stores of each version it publishes (`describe`): with the card it rendered
# itself from the files the digest covers, never the uploaded card, benchmark or leaderboard
# (ADR-0012).
VERSION_FORMAT = "mendari.registry-version/1"
# The card the registry renders, at most (a shipped one is about 30 KB): it is stored with the
# version and sent with every read of the agent.
MAX_CARD_BYTES = 1_000_000
PURGE_BATCH = 1_000  # archives `purge_archives` removes in one session under the lock, at most
_LOCK = 0x0E4_4B0B  # the registry's Postgres advisory lock (the audit store has its own)

# The registry's schema at its mark, `mendari-registry/4` in `hub_meta` (`core/db.py`): the
# first release's, the baseline, with its migrations (`_migrate`). Refused at open when made by
# a pre-release Mendari. It may share its database with the engine's: each checks only its own
# anchor and mark. One chain runs through `hub_events` (`record_event` reads its head over every
# row), so each event follows a different one: no two rows share a `prev_hash`, the first row's
# GENESIS included. The unique index `hub_events_prev_hash` makes the database itself refuse a
# second event chained after the same head (a fork), whatever a future writer gets wrong. Its
# `writer` is the version of the mark the release that chained the row writes, which the
# database's fence holds to this mark's (ADR-0028): NULL on older rows, never hashed. As
# `audit_events` (core/audit/). A second public withdrawal would poison the log for good
# (spec §10.6): the partial unique index covers public statements only. A writer before /4
# used those names for the original, private records, which stay behind the bridge.
REGISTRY_SCHEMA = Baseline(
    name="mendari-registry",
    version=4,
    anchor="hub_events",
    table="hub_meta",
    key="key",
    missing="not a Mendari registry (no registry chain in it): give the registry's --db",
    initial_reads=identity.opening_reads(ENGINE),
)
_TABLES = (
    """
CREATE TABLE IF NOT EXISTS hub_namespaces (
    name            TEXT PRIMARY KEY,
    publisher_type  TEXT NOT NULL,
    display_name    TEXT NOT NULL,
    created_at      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hub_keys (
    key_id      TEXT PRIMARY KEY,
    namespace   TEXT NOT NULL,
    public_pem  TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hub_versions (
    namespace       TEXT NOT NULL,
    name            TEXT NOT NULL,
    version         TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    archive_sha256  TEXT NOT NULL,
    metadata        TEXT NOT NULL,
    PRIMARY KEY (namespace, name, version)
);
CREATE TABLE IF NOT EXISTS hub_archives (
    archive_sha256  TEXT PRIMARY KEY,
    data            {blob} NOT NULL
);
CREATE TABLE IF NOT EXISTS hub_events (
    seq         {serial},
    subject     TEXT NOT NULL,
    event       TEXT NOT NULL,
    payload     TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    prev_hash   TEXT NOT NULL,
    hash        TEXT NOT NULL,
    writer      INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS hub_events_prev_hash ON hub_events (prev_hash);
CREATE INDEX IF NOT EXISTS hub_events_event_seq ON hub_events (event, seq);
CREATE UNIQUE INDEX IF NOT EXISTS hub_events_statement ON hub_events (subject, event)
    WHERE writer >= 4 AND event IN ('agent.published', 'agent.yanked');
CREATE TABLE IF NOT EXISTS hub_log_leaves (
    leaf          BIGINT PRIMARY KEY,
    seq           BIGINT UNIQUE,
    org           TEXT,
    org_prev      BIGINT,
    org_n         BIGINT,
    nonce         {blob},
    introduction  TEXT
);
CREATE INDEX IF NOT EXISTS hub_log_leaves_org ON hub_log_leaves (org, leaf);
CREATE INDEX IF NOT EXISTS hub_log_leaves_org_n ON hub_log_leaves (org, org_n);
CREATE TABLE IF NOT EXISTS hub_log_tiles (
    level   INTEGER NOT NULL,
    idx     BIGINT NOT NULL,
    width   INTEGER NOT NULL,
    hashes  {blob} NOT NULL,
    PRIMARY KEY (level, idx)
);
CREATE TABLE IF NOT EXISTS hub_log_heads (
    size  BIGINT NOT NULL,
    time  BIGINT NOT NULL,
    root  {blob} NOT NULL,
    note  TEXT NOT NULL,
    PRIMARY KEY (size, time)
);
CREATE TABLE IF NOT EXISTS hub_log_walked (
    one   INTEGER PRIMARY KEY CHECK (one = 1),
    walk  {blob} NOT NULL,
    mac   {blob} NOT NULL
);
CREATE TABLE IF NOT EXISTS hub_reviews (
    id          TEXT PRIMARY KEY,
    namespace   TEXT NOT NULL,
    name        TEXT NOT NULL,
    version     TEXT NOT NULL,
    digest      TEXT NOT NULL,
    risk_level  INTEGER NOT NULL,
    reviewer    TEXT NOT NULL,
    note        TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    ordinal     INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS hub_yanks (
    namespace   TEXT NOT NULL,
    name        TEXT NOT NULL,
    version     TEXT NOT NULL,
    record      TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (namespace, name, version)
);
CREATE TABLE IF NOT EXISTS hub_deletions (
    namespace   TEXT NOT NULL,
    name        TEXT NOT NULL,
    version     TEXT NOT NULL,
    reason      TEXT NOT NULL,
    deleted_by  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (namespace, name, version)
);
CREATE TABLE IF NOT EXISTS hub_meta (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hub_publisher_tokens (
    id            TEXT PRIMARY KEY,
    token_sha256  TEXT NOT NULL UNIQUE,
    namespace     TEXT NOT NULL,
    org           TEXT NOT NULL,
    owner         TEXT NOT NULL,
    name          TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    expires_at    TEXT NOT NULL,
    revoked_at    TEXT,
    revoked_by    TEXT
);
CREATE TABLE IF NOT EXISTS hub_token_use (
    token_id       TEXT PRIMARY KEY,
    last_used_day  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hub_claims (
    namespace   TEXT PRIMARY KEY,
    org         TEXT NOT NULL,
    claimed_by  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    status      TEXT NOT NULL,
    decided_by  TEXT,
    decided_at  TEXT,
    note        TEXT
);
CREATE TABLE IF NOT EXISTS hub_acceptances (
    namespace   TEXT NOT NULL,
    name        TEXT NOT NULL,
    version     TEXT NOT NULL,
    record      TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (namespace, name, version)
);
"""
    + site_store.SCHEMA
    + site_report_store.SCHEMA
    + publisher_evaluations.SCHEMA
    + RATE_SCHEMA
    + ";"
    + idempotency.schema(*idempotency.REGISTRY_TABLES)
)
# A receipt looks up a subject by equality. Approval also reads a namespace prefix.
# Postgres needs text_pattern_ops for that LIKE in a locale such as en_US.utf8.
_SUBJECT_INDEX = (
    ";\nCREATE INDEX IF NOT EXISTS hub_events_subject ON hub_events (subject{}, event, seq);"
)
SCHEMA = _TABLES + _SUBJECT_INDEX.format("")
_POSTGRES_SCHEMA = _TABLES + _SUBJECT_INDEX.format(" text_pattern_ops")


def _now() -> str:
    return clock.utc_iso("seconds")


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def token_id(token: str) -> str:
    """How the chain names a token: the start of its SHA-256, never the token."""
    return _sha(token)[:16]


# An owned publisher token (LP-19b): how long one may live, and how long its labels may be.
MAX_TOKEN_DAYS = 365
_TOKEN_ID = re.compile(r"^[0-9a-f]{16}$")
_TOKEN_FIELDS = (
    "id, namespace, org, owner, name, created_at, expires_at, revoked_at, revoked_by"  # no hash
)


def _owned(db: Session, token: str) -> dict[str, str] | None:
    """Whose an owned token is (`id`, `namespace`, `org`, `owner`), read in the caller's
    session; None for a token that is revoked, expired, or not an owned token at all."""
    return _owned_row(found_in(db, _token_read(Opening(), token)).row("token"))


def _token_read(opening: Opening, token: str | None) -> Opening:
    """`opening` with the read of an owned token's row (`token`), where there is a token."""
    if token is None:
        return opening
    return opening.read(
        "token",
        "SELECT id, namespace, org, owner, expires_at, revoked_at "
        "FROM hub_publisher_tokens WHERE token_sha256 = ?",
        (_sha(token),),
    )


def _owned_row(row: Mapping[str, Any] | None) -> dict[str, str] | None:
    """`_owned`'s answer from the token's row as read (None: no such token)."""
    if row is None or row["revoked_at"] is not None:
        return None
    if datetime.fromisoformat(row["expires_at"]) <= datetime.fromisoformat(_now()):
        return None
    return {key: str(row[key]) for key in ("id", "namespace", "org", "owner")}


class _ArchiveGone(Exception):
    """A publish's session found the archive it kept before the lock missing (removed by
    `purge-archives`, or by a refused publish of the same archive, after it was kept): rolled
    back, and the archive kept again once (`RegistryStore.publish`)."""


def _archive_read(opening: Opening, sha256: str) -> Opening:
    """`opening` with the read of whether `hub_archives` holds the archive `sha256`, by its key
    (`archive`)."""
    return opening.read(
        "archive", "SELECT archive_sha256 FROM hub_archives WHERE archive_sha256 = ?", (sha256,)
    )


def _withdrawal_read(opening: Opening, namespace: str, name: str, version: str) -> Opening:
    """One row under the same lock that lists a namespace, recalls and deletes. Neither
    a prior read of the version nor its submission's `listed` flag tells us its state now."""
    key = (namespace, name, version)
    where = "namespace = ? AND name = ? AND version = ?"
    return opening.read(
        "withdrawal",
        f"SELECT EXISTS (SELECT 1 FROM hub_yanks WHERE {where}) AS recalled, "
        f"EXISTS (SELECT 1 FROM hub_deletions WHERE {where}) AS deleted, "
        "NOT EXISTS (SELECT 1 FROM hub_claims WHERE namespace = ? "
        "AND status <> 'approved') AS listed",
        (*key, *key, namespace),
    )


# An archive no version that is not deleted needs: `delete`'s predicate, by the version an
# archive names (`archive.verify` ties it to one id and version, so that row, by its key, is
# the only one that can name its hash).
_UNNEEDED = (
    "NOT EXISTS (SELECT 1 FROM hub_versions v WHERE v.namespace = ? AND v.name = ? "
    "AND v.version = ? AND NOT EXISTS (SELECT 1 FROM hub_deletions d WHERE "
    "d.namespace = v.namespace AND d.name = v.name AND d.version = v.version))"
)


def _publish_reads(
    token: str | None, namespace: str, name: str, version: str, key_id: str, sha: str
) -> Opening:
    """What a publish reads before the registry's lock (on a reader) and again in its session's
    opening: the token (`token`), the version's row with whether it is deleted (`version`),
    the signing key's revocation (`revoked`), whether its archive is kept (`archive`), and the
    namespace's claim (`claim`). Each is keyed by the request's own values."""
    opening = _token_read(Opening(), token).read(
        "version",
        "SELECT v.version, d.version AS deleted FROM hub_versions v LEFT JOIN hub_deletions d ON "
        "d.namespace = v.namespace AND d.name = v.name AND d.version = v.version "
        "WHERE v.namespace = ? AND v.name = ? AND v.version = ?",
        (namespace, name, version),
    )
    opening.read("revoked", "SELECT key_id FROM hub_key_revocations WHERE key_id = ?", (key_id,))
    _archive_read(opening, sha)
    return opening.read(
        "claim", "SELECT org, status FROM hub_claims WHERE namespace = ?", (namespace,)
    )


def _refuse_publish(
    found: Found, token: str | None, namespace: str, name: str, version: str, key_id: str
) -> None:
    """A `HubError` for a publish that may not be stored, from what `_publish_reads` found: its
    token no longer the namespace's, its version published already (409), its key revoked."""
    _still_owned(found, token, namespace)
    if found.rows("version"):
        raise HubError(f"{namespace}/{name}@{version} is published; versions are immutable", 409)
    if found.rows("revoked"):  # as `archive.verify` answers a key that is not trusted
        raise HubError(f"the archive is signed by a key that is not trusted ({key_id})")


def _drop_refused_archive(
    db: Session, found: Found, namespace: str, name: str, version: str, sha: str
) -> None:
    """A publish refused under the registry's lock: the archive it kept before the lock removed
    where no version that is not deleted needs it, as the session's write, chaining nothing and
    committed (ADR-0038, point 6), its count from the session's opening (`_publish_reads`).
    Nothing to remove: the session is left to roll back."""
    where = (namespace, name, version)
    present = bool(found.rows("archive"))
    needed = [row for row in found.rows("version") if row["deleted"] is None]
    if present and not needed:
        db.commit_with(
            [
                Delete(
                    "hub_archives",
                    ("archive_sha256",),
                    ((sha,),),
                    where=_UNNEEDED,
                    where_params=where,
                    expected=1,
                )
            ],
            "",
        )


def _still_owned(found: Found, token: str | None, namespace: str) -> None:
    """Refuse, inside the write it allows, a token revoked or expired since its route checked it
    (a body read slowly, an archive checked for minutes), with the route's own answer: a token's
    word is read in the same transaction as the write (its opening's `token`, `_token_read`).
    None: the operator's command line."""
    if token is None:
        return
    owned = _owned_row(found.row("token"))
    if owned is None or owned["namespace"] != namespace:
        raise HubError(f"a token for namespace {namespace!r} is required", 403)


def _label(value: str, what: str, most: int) -> str:
    """One printable line of at most `most` characters (a token's name, owner or organization,
    and why an operator acted), or a `HubError` naming `what`."""
    if unshown(value):
        raise HubError(f"{what} is one printable line")
    value = " ".join(value.split())
    if not value or len(value) > most:
        raise HubError(f"{what} is 1 to {most} characters")
    return value


# A namespace claim (LP-19c). These names are the operator's alone to claim (`mendari registry
# claim`): each, and any name that starts with one and a dash.
RESERVED_NAMESPACES = ("mendari", "openhealth")
# A claim only holds a name until its first publish is reviewed: an organization holds a few.
MAX_PENDING_CLAIMS = 3


def reserved_namespace(name: str) -> bool:
    return any(name == held or name.startswith(f"{held}-") for held in RESERVED_NAMESPACES)


@dataclass(frozen=True)
class Viewer:
    """Who a read is for. A namespace is *listed* when its claim is approved or it has none
    (`RegistryStore.create_namespace`); one that is not is read only by its own token
    (`namespace`) and by a reviewer. To everyone else it answers as a namespace that does not
    exist."""

    namespace: str | None = None
    reviewer: bool = False

    def reads(self, namespace: str, unlisted: set[str]) -> bool:
        return self.reviewer or namespace == self.namespace or namespace not in unlisted


PUBLIC = Viewer()
REVIEWER = Viewer(reviewer=True)


# The rows the chain covers, by kind: the table, and how a row is named in the chain.
ROWS: dict[str, tuple[str, Callable[[Mapping[str, Any]], str]]] = {
    "namespaces": ("hub_namespaces", lambda row: str(row["name"])),
    "keys": ("hub_keys", lambda row: str(row["key_id"])),
    "publisher_tokens": ("hub_publisher_tokens", lambda row: str(row["id"])),
    "claims": ("hub_claims", lambda row: str(row["namespace"])),
    "versions": (
        "hub_versions",
        lambda row: _version_subject(row["namespace"], row["name"], row["version"]),
    ),
    "reviews": ("hub_reviews", lambda row: str(row["id"])),
    "yanks": (
        "hub_yanks",
        lambda row: _version_subject(row["namespace"], row["name"], row["version"]),
    ),
    "deletions": (
        "hub_deletions",
        lambda row: _version_subject(row["namespace"], row["name"], row["version"]),
    ),
    "acceptances": (
        "hub_acceptances",
        lambda row: _version_subject(row["namespace"], row["name"], row["version"]),
    ),
    # Sites and their keys (LP-22d, hub/sites.py).
    "sites": ("hub_sites", lambda row: str(row["id"])),
    "site_keys": ("hub_site_keys", lambda row: str(row["key_id"])),
    "tickets": ("hub_tickets", lambda row: str(row["id"])),  # LP-22e
    "site_reports": ("hub_site_reports", lambda row: str(row["id"])),  # LP-22f
    "corrections": ("hub_ticket_corrections", lambda row: str(row["ticket"])),
    # Publisher evaluations and revoked publisher keys (ADR-0020, hub/evaluations.py).
    "evaluations": ("hub_evaluations", lambda row: str(row["id"])),
    "key_revocations": ("hub_key_revocations", lambda row: str(row["key_id"])),
}


_TABLE_START = re.compile(r"CREATE TABLE IF NOT EXISTS (\w+) \(")


def _schema_columns(schema: str) -> dict[str, tuple[str, ...]]:
    """Each table `schema` makes, with its columns in their order (a line of a table's body
    that starts with a name and a type; never a table's own constraint, `PRIMARY KEY (...)`)."""
    found: dict[str, tuple[str, ...]] = {}
    table: str | None = None
    for line in schema.splitlines():
        started = _TABLE_START.match(line.strip())
        if started:
            table, found[started.group(1)] = started.group(1), ()
            continue
        if table is None:
            continue
        if line.strip().startswith(")"):
            table = None
            continue
        word = line.split()[0] if line.split() else ""
        if word and word.upper() not in ("PRIMARY", "UNIQUE", "FOREIGN", "CHECK"):
            found[table] += (word,)
    return found


# Every table of the registry, with its columns in their order: what `SELECT *` gives back of a
# row, which a converted session's projection of a row it writes names whole (`record_event`).
COLUMNS = _schema_columns(SCHEMA)


def _schema_key(table: str) -> tuple[str, ...]:
    """The columns of `table`'s primary key, as `SCHEMA` declares it."""
    body = SCHEMA.partition(f"CREATE TABLE IF NOT EXISTS {table} (")[2].partition("\n)")[0]
    named = re.search(r"PRIMARY KEY \(([^)]*)\)", body)
    if named is not None:
        return tuple(named[1].split(", "))
    return (next(line.split()[0] for line in body.splitlines() if "PRIMARY KEY" in line),)


# The primary key of each table `verify` reads by pages: the rows' and the archives'.
KEYS = {table: _schema_key(table) for table in (*(t for t, _ in ROWS.values()), "hub_archives")}


def _projection_problem(kind: str, row: Mapping[str, Any]) -> str | None:
    """Why `row` is not a whole row of `kind`'s table as `SELECT *` gives it back (None: it
    is): a column missing or one the table does not have. The chain hashes the projection, so
    one that is not whole would never verify."""
    table = ROWS[kind][0]
    columns = set(COLUMNS[table])
    if set(row) != columns:
        missing, extra = sorted(columns - set(row)), sorted(set(row) - columns)
        return f"a {kind} row laid out without {missing} or with {extra}"
    return None


# Every kind of event the registry chains: `record_event` refuses another, so this is the whole
# list, which the pin of what a writer writes holds for each mark (ADR-0028,
# `tests/test_writer_pin.py`). A new kind is added here.
REGISTRY_EVENTS = frozenset(
    {
        *("namespace.created", "namespace.publisher_type_set", "namespace.claimed"),
        *("namespace.approved", "namespace.refused"),
        *("key.added", "key.revoked", "token.issued", "token.revoked"),
        *("agent.published", "agent.reviewed", "agent.accepted", "agent.yanked"),
        *("agent.submitted", "agent.recalled", "agent.deleted"),
        *("evaluation.published", "evaluation.superseded", "report.shared"),
        *("site.registered", "site.verified", "site.refused", "site.closed"),
        *("site.key_added", "site.key_revoked", "site.ticket_issued", "site.ticket_reported"),
        *("site.ticket_withdrawn", "site.correction_opened"),
    }
)


_HUB_EVENT_COLUMNS = ("subject", "event", "payload", "created_at", "prev_hash", "hash", "writer")
_INSERT_EVENT = (
    "INSERT INTO hub_events (subject, event, payload, created_at, prev_hash, hash, writer) "
    "VALUES (?, ?, ?, ?, ?, ?, ?)"
)


def record_event(
    db: Session,
    event: str,
    subject: str,
    payload: Mapping[str, Any],
    *,
    row: tuple[str, str, tuple[Any, ...]] | None = None,
    stored: tuple[str, Mapping[str, Any]] | None = None,
) -> tuple[str, str]:
    """Append one chained event, in the caller's exclusive session (so with the write it
    records, or not at all). Hashed as the audit chain is (`core/audit/`). The row the write
    leaves is named, its kind and its hash in the event, so `verify` finds any later change to
    it, its removal, or a row with no event: in a converted session (ADR-0038) by `stored`, its
    kind and the row as the session's write lays it out, every column as `SELECT *` gives it
    back after the commit (notes/plans/e3-completion.md, section 2.4); in any other by `row`,
    its kind and the clause and parameters that select it, read back. The row names its writer,
    the version of the mark this release writes, which the database's fence holds to the
    store's (ADR-0028); it is not hashed. A kind `REGISTRY_EVENTS` does not list is refused,
    before anything is chained."""
    if event not in REGISTRY_EVENTS:
        raise ValueError(f"the registry chains no {event!r} event: list it in REGISTRY_EVENTS")
    if db.converted and row is not None:
        # The row a converted session's write leaves is not there before its write: it is named
        # by the projection the write lays out.
        raise RuntimeError("a converted session names the row it writes by its projection")
    payload = dict(payload)
    projected: Mapping[str, Any] | None = None
    if row is not None:
        kind, where, params = row
        table, name = ROWS[kind]
        written = db.one(f"SELECT * FROM {table} WHERE {where}", params)
        assert written is not None, (kind, where)
        projected = written
        payload["row"] = {"kind": kind, "key": name(written), "sha256": _row_sha(written)}
    if stored is not None:
        kind, projected = stored
        problem = _projection_problem(kind, projected)
        if problem is not None:
            raise ValueError(problem)
        name = ROWS[kind][1]
        payload["row"] = {"kind": kind, "key": name(projected), "sha256": _row_sha(projected)}
    publications.check_event(event, subject, payload, projected)
    head, created = read_chain_head(db, "hub_events")
    values = _event_values(head or GENESIS, created, subject, event, payload)
    if db.converted:  # laid out, and written last by the session's write (ADR-0038)
        db.stage("hub_events", _HUB_EVENT_COLUMNS, [values], [{"seq": None}])
    else:
        db.all(_INSERT_EVENT, values)
    keep_head(db, "hub_events", values[5], created)  # read once a transaction (ADR-0033)
    return values[4], values[5]  # unique predecessor and hash of this exact event


def _event_values(
    prev: str, created: str, subject: str, event: str, payload: Mapping[str, Any]
) -> tuple[str, str, str, str, str, str, int]:
    body = _canonical(payload)
    digest = _chain_hash(prev, subject, event, body, created)
    return subject, event, body, created, prev, digest, REGISTRY_SCHEMA.version


def _issue(db: Session, statement: publications.Statement) -> None:
    """A public statement is an event in its own right, with no new row evidence."""
    if statement.kind == "agent.published":
        record_event(db, "agent.published", statement.subject, statement.payload)
    else:
        record_event(db, "agent.yanked", statement.subject, statement.payload)


def _now_ms() -> str:
    return clock.utc_iso()


def _version_subject(namespace: str, name: str, version: str) -> str:
    return f"{namespace}/{name}@{version}"


_NOT_THE_CHECKPOINTS = (
    "the chain does not hold the checkpoint's head: it was rewritten or cut short from before "
    "the checkpoint, or the checkpoint is another registry's"
)


def _signing_key(to: str = "counter-sign") -> Ed25519PrivateKey | None:
    """The registry's signing key, or None when unset. One that is set and is not a key is the
    operator's to fix: a `503` that says what the registry cannot do (`to`) and what the setting
    must be, never the value."""
    try:
        return yank.registry_key()
    except Unavailable:
        raise
    except MendariError as error:
        raise HubError(f"the registry cannot {to}: {error}", 503) from None


# A single fixed-size row in the same opening as the business checks. Each field
# is an indexed lookup of a public constant. Bound the returned text even when a
# broken store holds a value much larger than any key or signed note.
_SIGNER_FIELDS = (
    "log.origin",
    "log.root",
    identity.EXPECTED,
    identity.INTRODUCTION,
    identity.ACCEPTANCE,
)
_SIGNER_SQL = "SELECT " + ", ".join(
    f"""(SELECT CASE WHEN length(value) <= {log_format.MAX_NOTE_BYTES} THEN value ELSE '' END
         FROM hub_meta WHERE key = '{name}') AS "{name}" """
    for name in _SIGNER_FIELDS
)


def _signer_read(opening: Opening) -> Opening:
    return opening.read("signer", _SIGNER_SQL)


def _require_signer(found: Found, key: Ed25519PrivateKey | None) -> None:
    """Enforce the original signer. Before log enrollment a registry may defer
    counter-signing and backfill its unsigned publications with that same key."""
    (row,) = found.rows("signer")
    meta = {name: row[name] for name in _SIGNER_FIELDS if row[name] is not None}
    try:
        pair = identity.bound(meta)
        required = identity.acceptance_key(meta) if pair is None else pair[1]
        if (
            required is None
            or (pair is None and key is None)
            or (key is not None and key.public_key().public_bytes_raw() == required)
        ):
            return
    except log_format.LogRefused:
        pass
    raise HubError("the registry cannot confirm its original acceptance key", 503)


# The versions not counter-signed yet that the clause selects, each with its archive's bytes
# (`archive_data`, NULL where it is missing) for `_not_genuine`, which checks them again.
_WAITING = (
    "SELECT v.namespace, v.name, v.version, v.archive_sha256, v.metadata, "
    "ar.data AS archive_data FROM hub_versions v "
    "LEFT JOIN hub_deletions d ON d.namespace = v.namespace AND d.name = v.name "
    "AND d.version = v.version "
    "LEFT JOIN hub_acceptances a ON a.namespace = v.namespace AND a.name = v.name "
    "AND a.version = v.version "
    "LEFT JOIN hub_archives ar ON ar.archive_sha256 = v.archive_sha256 "
    "WHERE d.version IS NULL AND a.version IS NULL"
)


def _waiting(rows: list[dict[str, Any]]) -> list[tuple[dict[str, Any], bytes | None]]:
    """What `_WAITING` read: each version (its key, archive and metadata) with its archive's
    bytes, in the order they are counter-signed (by agent, then `precedence`)."""
    found = [
        (
            {k: v for k, v in row.items() if k != "archive_data"},
            None if row["archive_data"] is None else bytes(row["archive_data"]),
        )
        for row in rows
    ]
    return sorted(
        found,
        key=lambda each: (each[0]["namespace"], each[0]["name"], precedence(each[0]["version"])),
    )


def _not_genuine(
    version: Mapping[str, Any], data: bytes | None, listed: list[dict[str, Any]]
) -> str | None:
    """Why a stored version is not one the registry could have accepted (None: it is), checked
    again from what is stored before it is counter-signed after the fact: its archive (`data`,
    None where it is missing) is there and hashes to its name, is signed by a key of its
    namespace (`listed`, its keys' rows, `key_id` and `public_pem`), its signed manifest names
    this agent, version, digest and that key, and no file the agent digest covers holds a NUL
    byte (ADR-0034: a publish refuses one, which a registry up to 0.3.1 accepted). A row
    written straight into the database with no archive a namespace key signed fails here,
    without anything extracted."""
    stored = json.loads(version["metadata"])
    digest, publisher_key = stored.get("digest"), stored.get("key_id")
    if not (
        isinstance(digest, str) and digest and isinstance(publisher_key, str) and publisher_key
    ):
        return "it was stored without a digest or a publisher key"
    namespace, name, number = _key(version)
    if data is None:
        return "its archive is missing"
    if hashlib.sha256(data).hexdigest() != version["archive_sha256"]:
        return "its archive is not the bytes its name hashes"
    try:
        keys = {
            str(k["key_id"]): archive.load_public_key(str(k["public_pem"]).encode()) for k in listed
        }
        if any(archive.key_id(key) != key_id for key_id, key in keys.items()):
            return "a key of its namespace is not the key its id names"
        verified = archive.verify(data, keys)
    except HubError as error:
        return str(error)
    manifest = verified.manifest
    if (manifest.get("id"), manifest.get("version")) != (f"{namespace}/{name}", number):
        return "its archive is another agent or version"
    if manifest.get("digest") != digest or verified.key_id != publisher_key:
        return "its archive is another build, or signed by another key, than it records"
    nul = nul_byte_files(verified.files)
    if nul:
        return nul_byte_problem(nul[0])
    return None


def _countersign(
    db: Session, key: Ed25519PrivateKey, version: Mapping[str, Any], by: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Counter-sign one version as it becomes listed (`hub/acceptance.py`), in the caller's
    converted exclusive session, whose archive was verified (this publish, or `_not_genuine`
    just now): the record signed, and the row of `hub_acceptances` the caller's write inserts,
    with its chained `agent.accepted` laid out. Ed25519 under the lock, as CPU: it signs the
    version as stored, which only the session's opening gives (notes/plans/e3-completion.md,
    section 2.6)."""
    stored = json.loads(version["metadata"])
    digest, publisher_key = stored["digest"], stored["key_id"]
    namespace, name, number = _key(version)
    record = acceptance.sign(
        agent=f"{namespace}/{name}",
        version=number,
        digest=digest,
        archive_sha256=str(version["archive_sha256"]),
        publisher_key_id=publisher_key,
        key=key,
    )
    row = {
        "namespace": namespace,
        "name": name,
        "version": number,
        "record": json.dumps(record, sort_keys=True),
        "created_at": _now_ms(),
    }
    record_event(
        db,
        "agent.accepted",
        _version_subject(namespace, name, number),
        {f: record[f] for f in ("agent", "version", "digest", "archive_sha256", "key_id")}
        | {"by": by},
        stored=("acceptances", row),
    )
    return dict(record), row


def stated_head(statement: Any, public: Ed25519PublicKey | None = None) -> str:
    """The head a registry checkpoint names (`hub/checkpoint.py`), once its signature holds with
    `public` (None: this registry's own key). A `HubError` says why it is not one."""
    if public is None:
        own = _signing_key("check a checkpoint")
        if own is None:
            raise HubError(f"a checkpoint is checked with the registry's key: set {yank.KEY_ENV}")
        public = own.public_key()
    why = chain_checkpoint.problem(statement, public)
    if why is not None:
        raise HubError(f"the checkpoint is refused: {why}")
    return str(statement["head"])


@dataclass(frozen=True)
class _RegistryRecall:
    key: Ed25519PrivateKey
    reason: str
    severity: str


class RegistryStore(
    RateBuckets,
    site_store.SiteStore,
    site_report_store.SiteReportStore,
    publisher_evaluations.EvaluationStore,
):
    def __init__(
        self,
        target: str | Path,
        *,
        migrate_url: str | None = None,
        read_only: bool = False,
        migrate: bool = False,
    ):
        """`migrate` brings a store an older release made up to this one's schema (ADR-0028);
        without it such a store is opened to read only, and every write raises `NotMigrated`
        (`writes_refused`). As the engine's store (`core/audit/`)."""
        postgres = str(target).startswith(("postgres://", "postgresql://"))
        self._db: Backend = connect(
            str(target),
            schema=_POSTGRES_SCHEMA if postgres else SCHEMA,
            migration=_migrate,
            first_rows=_first_rows,
            lock_key=_LOCK,
            baseline=REGISTRY_SCHEMA,
            migrate_url=migrate_url,
            read_only=read_only,
            migrate=migrate,
        )

        self.idempotency = idempotency.IdempotencyKeys(self._db, idempotency.REGISTRY_TABLES)

    @property
    def backend(self) -> str:
        return self._db.kind

    def _confirmed_signer(self, to: str) -> Ed25519PrivateKey | None:
        """A command or public key read that needs no exclusive transaction."""
        key = _signing_key(to)
        with self._db.session(exclusive=False) as db:
            _require_signer(found_in(db, _signer_read(Opening())), key)
        return key

    @property
    def store_name(self) -> str:
        """The store's name as its mark gives it (`mendari-registry`)."""
        return self._db.baseline.name

    @property
    def writes_refused(self) -> WritesRefused | None:
        """Why this store writes nothing (ADR-0028), None while it may."""
        return self._db.refusal

    def ping(self, timeout_s: float) -> None:
        """Read this registry's own writer mark and chain within the caller's budget."""
        self._db.check_mark(timeout_s)

    @property
    def migrated(self) -> tuple[int, int] | None:
        """The versions this open migrated the store from and to, None when it migrated none."""
        return self._db.migrated

    def on_fenced(self, callback: Callable[[WriterFenced], None]) -> None:
        """Call `callback` once, when the database first fences this store."""
        self._db.on_fenced = callback

    def purge_keys(self, *, timeout_s: float) -> int:
        """Sweep expired administration keys off the chain, only at this store's mark."""
        self._db.check_mark(timeout_s)
        total = 0
        while True:
            gone = self.idempotency.purge(batch=idempotency.PURGE_BATCH)
            total += gone
            if gone < idempotency.PURGE_BATCH:
                return total

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> RegistryStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # -- namespaces, keys, tokens -------------------------------------------------------------

    def create_namespace(
        self, name: str, publisher_type: str, display_name: str, *, by: str = "operator"
    ) -> dict[str, Any]:
        """A namespace with no claim, listed at once. No route or command makes one (a namespace
        is claimed, `claim`): this is the store's own, for tests. Chained `namespace.created`."""
        if not _NAME.match(name):
            raise HubError("a namespace is lowercase letters, digits and dashes")
        opening = Opening().read(
            "namespace", "SELECT name FROM hub_namespaces WHERE name = ?", (name,)
        )
        # The name in the opening; the namespace and its event in one write sent with its
        # COMMIT (ADR-0038).
        with self._db.session(exclusive=True, reads=opening.reads) as db:
            if found_in(db, opening).rows("namespace"):
                raise HubError(f"namespace {name!r} exists", 409)
            made = {
                "name": name,
                "publisher_type": publisher_type,
                "display_name": display_name or name,
                "created_at": _now(),
            }
            record_event(
                db,
                "namespace.created",
                f"namespace:{name}",
                {"namespace": name, "publisher_type": publisher_type, "by": by},
                stored=("namespaces", made),
            )
            db.commit_with([Insert("hub_namespaces", *laid(made))], "")
        return read_back(lambda: self.namespace(name, REVIEWER))

    def set_publisher_type(
        self, name: str, publisher_type: str, *, by: str = "operator", if_changed: bool = False
    ) -> dict[str, Any]:
        opening = Opening().read(
            "namespace", "SELECT * FROM hub_namespaces WHERE name = ?", (name,)
        )
        retry = admin_keys.prepare(opening, "set_publisher_type", by, join="namespace")
        with self._db.session(exclusive=True, reads=opening.reads) as db:
            held = admin_keys.opened(db, opening, retry).row("namespace")
            if held is None:
                raise HubError(f"no namespace {name!r}", 404)
            if if_changed and held["publisher_type"] == publisher_type:
                # The request itself supplies this closed value. Its committed key proves
                # the equality check under the lock, including at namespace creation.
                admin_keys.commit(db, retry, (name,), [])
                return {"publisher_type": publisher_type, "changed": False}
            record_event(
                db,
                "namespace.publisher_type_set",
                f"namespace:{name}",
                {"namespace": name, "publisher_type": publisher_type, "by": by},
                stored=("namespaces", {**held, "publisher_type": publisher_type}),
            )
            retyped = Update(
                "hub_namespaces", ("name",), ("publisher_type",), ((name, publisher_type),)
            )
            admin_keys.commit(db, retry, (name,), [retyped])
        if if_changed:
            return {"publisher_type": publisher_type, "changed": True}
        return read_back(lambda: self.namespace(name, REVIEWER))

    def namespace(self, name: str, viewer: Viewer = PUBLIC) -> dict[str, Any]:
        """A namespace and its keys, with whether it is `listed`. Each key carries `revoked_at`:
        when `revoke_key` revoked it, None while it is live (it signs nothing after that time).
        Its `claim` is shown to its own token and to a reviewer only (None to the public, and for
        a namespace with none)."""
        with self._db.session(exclusive=False) as db:
            row = db.one("SELECT * FROM hub_namespaces WHERE name = ?", (name,))
            unlisted = self._unlisted(db)
            if row is None or not viewer.reads(name, unlisted):
                raise HubError(f"no namespace {name!r}", 404)
            keys = db.all(
                "SELECT key_id, public_pem, created_at FROM hub_keys WHERE namespace = ? "
                "ORDER BY created_at",
                (name,),
            )
            revoked = {
                str(r["key_id"]): str(r["created_at"])
                for r in db.all(
                    "SELECT key_id, created_at FROM hub_key_revocations WHERE namespace = ?",
                    (name,),
                )
            }
            keys = [{**key, "revoked_at": revoked.get(str(key["key_id"]))} for key in keys]
            claim = None
            if viewer.reviewer or viewer.namespace == name:
                claim = db.one("SELECT * FROM hub_claims WHERE namespace = ?", (name,))
        return {**row, "keys": keys, "listed": name not in unlisted, "claim": claim}

    # -- claims -------------------------------------------------------------------------------

    def _unlisted(self, db: Session) -> set[str]:
        """The namespaces that are not listed: each with a claim that is not approved. The one
        rule every read applies (`Viewer.reads`)."""
        rows = db.all("SELECT namespace FROM hub_claims WHERE status <> 'approved'")
        return {str(row["namespace"]) for row in rows}

    def claim(
        self,
        name: str,
        *,
        org: str,
        by: str,
        display_name: str = "",
        reserved: bool = False,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Claim a namespace for an organization (LP-19c): the namespace is made, `community`,
        with its claim `pending`, in one transaction. Refused: a reserved name (but to the
        operator, `reserved`), a name that exists (409), and an organization that already holds
        `MAX_PENDING_CLAIMS` pending claims (409). Chained `namespace.created` then
        `namespace.claimed`, each with the organization (and why, when an operator claimed)."""
        if not _NAME.match(name):
            raise HubError("a namespace is lowercase letters, digits and dashes")
        if reserved_namespace(name) and not reserved:
            raise HubError(f"the namespace {name!r} is reserved")
        org, by = _label(org, "the organization", 200), _label(by, "the claimant", 200)
        shown = _label(display_name, "the display name", 200) if display_name.strip() else name
        payload: dict[str, Any] = {"namespace": name, "org": org, "by": by}
        if reason is not None:
            payload["reason"] = _label(reason, "the reason", 200)
        opening = Opening().read(
            "namespace", "SELECT name FROM hub_namespaces WHERE name = ?", (name,)
        )
        opening.read(
            "pending",
            "SELECT COUNT(*) AS n FROM hub_claims WHERE org = ? AND status = 'pending'",
            (org,),
        )
        # The name and the organization's pending claims in the opening; the namespace, its
        # claim and their events in one write sent with its COMMIT (ADR-0038).
        retry = admin_keys.prepare(opening, "claim_namespace", by, org, join="pending")
        with self._db.session(exclusive=True, reads=opening.reads) as db:
            found = admin_keys.opened(db, opening, retry)
            if found.rows("namespace"):
                raise HubError(f"namespace {name!r} exists", 409)
            held = found.row("pending")
            if held is not None and int(held["n"]) >= MAX_PENDING_CLAIMS:
                raise HubError(
                    f"an organization holds {MAX_PENDING_CLAIMS} pending claims at most: "
                    "publish to one and have it reviewed first",
                    409,
                )
            created = _now()
            made = {
                "name": name,
                "publisher_type": "community",
                "display_name": shown,
                "created_at": created,
            }
            claimed = {
                "namespace": name,
                "org": org,
                "claimed_by": by,
                "created_at": created,
                "status": "pending",
                "decided_by": None,
                "decided_at": None,
                "note": None,
            }
            record_event(
                db,
                "namespace.created",
                f"namespace:{name}",
                {"namespace": name, "publisher_type": "community", "org": org, "by": by},
                stored=("namespaces", made),
            )
            reference = record_event(
                db, "namespace.claimed", f"namespace:{name}", payload, stored=("claims", claimed)
            )
            admin_keys.commit(
                db,
                retry,
                reference,
                [Insert("hub_namespaces", *laid(made)), Insert("hub_claims", *laid(claimed))],
            )
        return claimed

    def decide_claim(self, name: str, *, approve: bool, by: str, note: str = "") -> dict[str, Any]:
        """Approve or refuse a pending claim, once. Approval needs a published version that is
        not deleted (there is nothing to review otherwise); from then the namespace is listed,
        with every version it has and will have, and each one it has is counter-signed (when
        the registry has a signing key). A refused namespace stays taken and never lists.
        Chained `namespace.approved` or `namespace.refused` with the organization."""
        by = _label(by, "who decides", 200)
        note = _label(note, "the note", 300) if note.strip() else ""
        own = _signing_key() if approve else None
        opening = Opening().read("claim", "SELECT * FROM hub_claims WHERE namespace = ?", (name,))
        if approve:
            _signer_read(opening)
            publications.approval_reads(opening, name, self.backend)
        checked = admin_approval.prepare(self._db, opening, name) if own is not None else None
        # The chain, claim and exact version identities in the opening. The archives
        # were checked on a reader. The decision and every statement still commit together.
        retry = admin_keys.prepare(opening, "decide_namespace", by, join="claim")
        with self._db.session(exclusive=True, reads=opening.reads) as db:
            found = admin_keys.opened(db, opening, retry)
            claim = found.row("claim")
            if claim is None:
                raise HubError(f"no claim on namespace {name!r}", 404)
            if claim["status"] != "pending":
                raise HubError(f"the claim on {name!r} is already {claim['status']}", 409)
            if approve:
                _require_signer(found, own)
            public = publications.at_approval(found) if approve else []
            if approve and not any(s.kind == "agent.published" for s in public):
                raise HubError(
                    f"namespace {name!r} has no published version to review: a claim is "
                    "approved with its first publish",
                    409,
                )
            status = "approved" if approve else "refused"
            changed = {"status": status, "decided_by": by, "decided_at": _now(), "note": note}
            decided = {"namespace": name, "org": claim["org"], "by": by, "note": note}
            row = ("claims", {**claim, **changed})
            # Each name written out: the route inventory reads them (tests/test_shipped.py).
            if approve:
                reference = record_event(
                    db, "namespace.approved", f"namespace:{name}", decided, stored=row
                )
                for statement in public:
                    _issue(db, statement)
            else:
                reference = record_event(
                    db, "namespace.refused", f"namespace:{name}", decided, stored=row
                )
            writes: list[Write] = [
                Update("hub_claims", ("namespace",), tuple(changed), ((name, *changed.values()),))
            ]
            if own is not None and checked is not None:
                accepted = [_countersign(db, own, v, by)[1] for v in checked.ready(found)]
                if accepted:
                    writes.append(Insert("hub_acceptances", *laid(*accepted)))
            admin_keys.commit(db, retry, reference, writes)
        return {**claim, **changed}

    def claims(
        self,
        *,
        org: str | None = None,
        status: str | None = None,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        """The claims, oldest first: of one organization, in one status, or all (the operator's
        and a reviewer's view)."""
        clauses, params = [], []
        for column, value in (("org", org), ("status", status), ("namespace", namespace)):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._db.session(exclusive=False) as db:
            return db.all(
                f"SELECT * FROM hub_claims{where} ORDER BY created_at, namespace", tuple(params)
            )

    def add_key(
        self,
        namespace: str,
        public_pem: str,
        *,
        by: str = "operator",
        most: int | None = None,
        token: str | None = None,
    ) -> str:
        """Register a publisher key for `namespace`; with `most`, refused (409) once the
        namespace has that many keys, counted in the write's own exclusive session so two
        requests at once cannot both pass the count. With `token`, the publisher's that sent
        it, checked again in that session (`_still_owned`)."""
        key = archive.load_public_key(public_pem.encode())
        key_id = archive.key_id(key)
        if idempotency.claimed() is None:  # a keyed writer checks the held namespace at open
            self.namespace(namespace, REVIEWER)
        opening = _token_read(Opening(), token)
        if most is not None:
            opening.read(
                "count", "SELECT COUNT(*) AS n FROM hub_keys WHERE namespace = ?", (namespace,)
            )
        opening.read("owner", "SELECT namespace FROM hub_keys WHERE key_id = ?", (key_id,))
        opening.read("site", "SELECT key_id FROM hub_site_keys WHERE key_id = ?", (key_id,))
        opening.read(
            "revoked", "SELECT key_id FROM hub_key_revocations WHERE key_id = ?", (key_id,)
        )
        # The token, the namespace's keys and this key's other roles in the opening; the key
        # and its event in one write sent with its COMMIT (ADR-0038).
        retry = admin_keys.prepare(opening, "add_publisher_key", by, join="count", holder=namespace)
        with self._db.session(exclusive=True, reads=opening.reads) as db:
            found = admin_keys.opened(db, opening, retry)
            _still_owned(found, token, namespace)
            owner = found.row("owner")
            held = found.row("count")
            if (
                (owner is None or retry is None)
                and most is not None
                and held is not None
                and int(held["n"]) >= most
            ):
                raise HubError(f"a namespace has {most} publisher keys at most", 409)
            if owner and owner["namespace"] != namespace:
                raise HubError("that key belongs to another namespace", 409)
            if found.rows("site"):  # one key never signs in two roles (LP-22d)
                raise HubError("that key is a site's key: a publisher key signs agents only", 409)
            if owner is not None and found.rows("revoked"):
                # Registered again, it would still sign nothing: said so, never a quiet 201.
                raise HubError(
                    "that key was revoked and signs nothing again: make a new key "
                    "(`mendari keys generate`) and register it",
                    409,
                )
            writes: list[Write] = []
            if owner is None:
                added = {
                    "key_id": key_id,
                    "namespace": namespace,
                    "public_pem": archive.public_pem(key).decode(),
                    "created_at": _now(),
                }
                record_event(
                    db,
                    "key.added",
                    f"namespace:{namespace}",
                    {"namespace": namespace, "key_id": key_id, "by": by},
                    stored=("keys", added),
                )
                writes.append(Insert("hub_keys", *laid(added)))
            admin_keys.commit(db, retry, (key_id,), writes)
        return key_id

    def revoke_key(self, namespace: str, key_id: str, *, reason: str, by: str) -> dict[str, Any]:
        """Revoke one of a namespace's publisher keys (the operator's `mendari registry
        revoke-key`): it signs no archive, recall or evaluation after, and the evaluations it
        signed leave the Hub's comparison and stay listed (ADR-0020). Its row stays, so what it
        signed before still verifies. Chained `key.revoked`; a key is revoked once (409)."""
        reason = _label(reason, "why the key is revoked", yank.MAX_REASON)
        self.namespace(namespace, REVIEWER)
        opening = Opening().read(
            "key",
            "SELECT key_id FROM hub_keys WHERE key_id = ? AND namespace = ?",
            (key_id, namespace),
        )
        opening.read(
            "revoked", "SELECT key_id FROM hub_key_revocations WHERE key_id = ?", (key_id,)
        )
        with self._db.session(exclusive=True, reads=opening.reads) as db:
            found = found_in(db, opening)
            if not found.rows("key"):
                raise HubError("no such key of this namespace", 404)
            if found.rows("revoked"):
                raise HubError("that key is revoked already", 409)
            revoked = {
                "key_id": key_id,
                "namespace": namespace,
                "reason": reason,
                "revoked_by": by,
                "created_at": _now_ms(),
            }
            record_event(
                db,
                "key.revoked",
                f"namespace:{namespace}",
                {"namespace": namespace, "key_id": key_id, "reason": reason, "by": by},
                stored=("key_revocations", revoked),
            )
            db.commit_with([Insert("hub_key_revocations", *laid(revoked))], "")
        return {"namespace": namespace, "key_id": key_id, "revoked": True}

    def mint_token(
        self,
        namespace: str,
        *,
        org: str,
        owner: str,
        name: str,
        days: int,
        by: str,
        reason: str | None = None,
        live_most: int | None = None,
        day_most: int | None = None,
    ) -> dict[str, Any]:
        """A publisher token for `namespace` that belongs to `owner` in `org`, lives `days`
        (1 to `MAX_TOKEN_DAYS`) and can be revoked (LP-19b). The answer holds the token, the one
        time it is shown: the store keeps its SHA-256. Chained `token.issued` with the
        organization, the owner and the expiry (and why, when an operator minted it).

        With `live_most`, refused (409) when `org` has that many working tokens (not revoked,
        not expired) for `namespace`; with `day_most`, refused (429) when `org` minted that
        many in the last 24 hours. Both are counted in the write's own exclusive session, so
        requests at once cannot all pass the count."""
        if idempotency.claimed() is None:  # a keyed writer checks the held namespace at open
            self.namespace(namespace, REVIEWER)
        if isinstance(days, bool) or not 1 <= days <= MAX_TOKEN_DAYS:
            raise HubError(f"a token lives 1 to {MAX_TOKEN_DAYS} days")
        org, owner = _label(org, "the organization", 200), _label(owner, "the owner", 200)
        name = _label(name, "the token's name", 80)
        payload: dict[str, Any] = {}
        if reason is not None:
            payload["reason"] = _label(reason, "the reason", 200)
        created = _now()
        expires = (datetime.fromisoformat(created) + timedelta(days=days)).isoformat(
            timespec="seconds"
        )
        opening = Opening()
        if live_most is not None or day_most is not None:
            # Every issued token stores UTC ISO seconds. Both comparisons are strict:
            # a token expiring now is not live and one issued a day ago leaves the count.
            yesterday = (datetime.fromisoformat(created) - timedelta(days=1)).isoformat(
                timespec="seconds"
            )
            opening.read(
                "tokens",
                "SELECT COUNT(CASE WHEN namespace = ? AND revoked_at IS NULL "
                "AND expires_at > ? THEN 1 END) AS live, "
                "COUNT(CASE WHEN created_at > ? THEN 1 END) AS issued "
                "FROM hub_publisher_tokens WHERE org = ?",
                (namespace, created, yesterday, org),
            )
        retry = admin_keys.prepare(
            opening, "mint_publisher_token", by, org, join="tokens", holder=namespace
        )
        with self._db.session(exclusive=True, reads=opening.reads) as db:
            caps = admin_keys.opened(db, opening, retry).row("tokens")
            token = "ohr_" + secrets.token_urlsafe(32)
            if caps is not None:
                if live_most is not None and int(caps["live"]) >= live_most:
                    raise HubError(
                        f"a namespace has {live_most} working tokens at most: revoke one first", 409
                    )
                if day_most is not None and int(caps["issued"]) >= day_most:
                    raise HubError(f"an organization mints {day_most} tokens a day at most", 429)
            minted = {
                "id": token_id(token),
                "token_sha256": _sha(token),
                "namespace": namespace,
                "org": org,
                "owner": owner,
                "name": name,
                "created_at": created,
                "expires_at": expires,
                "revoked_at": None,
                "revoked_by": None,
            }
            # The answer is the row as this write keeps it: the token is shown this once, so it
            # is never answered from a read the store could refuse after the write was kept
            # (ADR-0029; a busy read-back lost it, `PartlyDone`, the token kept unseen).
            row = {field: minted[field] for field in _TOKEN_FIELDS.split(", ")}
            reference = record_event(
                db,
                "token.issued",
                f"namespace:{namespace}",
                {
                    "namespace": namespace,
                    "token_id": token_id(token),
                    "org": org,
                    "owner": owner,
                    "expires_at": expires,
                    "by": by,
                    **payload,
                },
                stored=("publisher_tokens", minted),
            )
            admin_keys.commit(db, retry, reference, [Insert("hub_publisher_tokens", *laid(minted))])
        return {**row, "last_used_day": None, "token": token}  # never used: it is new

    def tokens(
        self,
        *,
        org: str | None = None,
        namespace: str | None = None,
        ids: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        """The owned tokens, oldest first: of one organization, of one namespace, or all (the
        operator's view). Each with the last day it was used, never its secret or its hash."""
        clauses, params = [], []
        for column, value in (("org", org), ("namespace", namespace)):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        if ids is not None:
            clauses.append(f"id IN ({', '.join('?' * len(ids))})" if ids else "1 = 0")
            params.extend(ids)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._db.session(exclusive=False) as db:
            rows = db.all(
                f"SELECT {_TOKEN_FIELDS} FROM hub_publisher_tokens{where} ORDER BY created_at, id",
                tuple(params),
            )
            used = {
                str(r["token_id"]): str(r["last_used_day"])
                for r in db.all("SELECT token_id, last_used_day FROM hub_token_use")
            }
        return [{**row, "last_used_day": used.get(str(row["id"]))} for row in rows]

    def revoke_token(
        self,
        id: str,
        *,
        org: str | None,
        by: str,
        reason: str | None = None,
        return_token: bool = True,
    ) -> dict[str, Any]:
        """Revoke an owned token, at once and for good. `org` is the organization acting: a
        token of another one answers as one that does not exist (None: the operator, any
        organization). Chained `token.revoked` with the row as it now stands; revoking a
        revoked token changes nothing and chains nothing."""
        payload: dict[str, Any] = {}
        if reason is not None:
            payload["reason"] = _label(reason, "the reason", 200)
        opening = Opening()
        if _TOKEN_ID.fullmatch(id):
            opening.read("token", "SELECT * FROM hub_publisher_tokens WHERE id = ?", (id,))
        retry = admin_keys.prepare(opening, "revoke_publisher_token", by, org, join="token")
        with self._db.session(exclusive=True, reads=opening.reads) as db:
            row = admin_keys.opened(db, opening, retry).row("token")
            if row is None or (org is not None and row["org"] != org):
                raise HubError("no such token", 404)
            writes: list[Write] = []
            if row["revoked_at"] is None:
                changed = {"revoked_at": _now(), "revoked_by": by}
                record_event(
                    db,
                    "token.revoked",
                    f"namespace:{row['namespace']}",
                    {
                        "namespace": row["namespace"],
                        "token_id": id,
                        "org": row["org"],
                        "by": by,
                        **payload,
                    },
                    stored=("publisher_tokens", {**row, **changed}),
                )
                revoked = Update(
                    "hub_publisher_tokens", ("id",), tuple(changed), ((id, *changed.values()),)
                )
                writes.append(revoked)
            admin_keys.commit(db, retry, (id,), writes)
        if not return_token:
            return {}
        (revoked_row,) = read_back(lambda: self.tokens(ids=(id,)))
        return revoked_row

    def publisher(self, token: str) -> dict[str, str] | None:
        """Whose an owned token is (`id`, `namespace`, `org`, `owner`), in one read; None for a
        token that is revoked, expired, or not an owned token at all."""
        with self._db.session(exclusive=False) as db:
            return _owned(db, token)

    def token_used(self, id: str) -> None:
        """Note that an owned token was used today (the deployment's day, `core/clock.py`).
        Outside the chain, as the rate buckets are, and a write only on a token's first use of
        a day."""
        day = clock.today().isoformat()
        with repeatable(), self._db.session(exclusive=False, counter=True) as db:
            row = db.one("SELECT last_used_day FROM hub_token_use WHERE token_id = ?", (id,))
            if row is not None and str(row["last_used_day"]) >= day:
                return
            db.all(
                "INSERT INTO hub_token_use (token_id, last_used_day) VALUES (?, ?) "
                "ON CONFLICT (token_id) DO UPDATE SET last_used_day = excluded.last_used_day "
                "WHERE hub_token_use.last_used_day < excluded.last_used_day",
                (id, day),
            )

    # -- agents ----------------------------------------------------------------------------------

    def publish(
        self,
        namespace: str,
        name: str,
        version: str,
        data: bytes,
        *,
        by: str = "operator",
        token: str | None = None,
    ) -> dict[str, Any]:
        """Check a signed archive and store it as this version (the module's docstring says
        what is checked). `token` is the publisher token the request was let through on (None:
        no token, the operator's own call). The checks take minutes at most, so that token and
        the key that signed the archive are read again as the version is written, under the lock
        `revoke_token` and `revoke_key` write under: one revoked (or a token expired) meanwhile
        publishes nothing, answered as at the start, and a stored version always precedes its
        key's revocation."""
        publications.require_version(namespace, name, version)
        revoked = self.revoked_keys(namespace)
        keys = {
            k["key_id"]: archive.load_public_key(k["public_pem"].encode())
            for k in self.namespace(namespace, REVIEWER)["keys"]
            if k["key_id"] not in revoked
        }
        if not keys:
            raise HubError(f"namespace {namespace!r} has no publisher key")
        own = _signing_key()  # a key that is set and is not one fails here, before any work
        try:  # so does a setting that is not one: the operator's to fix, never the agent's
            checks = regression.enabled()
        except Unavailable:
            raise
        except MendariError as error:
            raise HubError(f"the registry cannot check versions: {error}", 503) from None
        self._refuse_existing(namespace, name, version)  # before any work on the archive
        verified = archive.verify(data, keys)
        if (verified.manifest.get("id"), verified.manifest.get("version")) != (
            f"{namespace}/{name}",
            version,
        ):
            raise HubError("the archive is not this agent and version")
        # A site's cases are never published. `archive.build` looks before it signs; a client
        # that did not is refused here, on the files it sent, and nothing of them is kept.
        archive.refuse_site_cases(verified.files)
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch) / "agent"
            try:
                # Checked on the engine its pullers run, against this release's bundled agents:
                # one whose covered file holds a NUL byte does not load (ADR-0034), named.
                agent = archive.extract(verified, root, origin="hub")
                # What `mendari validate` refuses, refused here (LP-20b, `evals/validation.py`).
                _refuse_invalid(agent)
                metadata = describe(agent, verified)
                if checks:  # in a child process of its own (`hub/regression.py`)
                    with regression.slot():  # at most a few at once; else 503, try again
                        metadata["regression"] = regression.check(
                            root, self._previous_check(namespace, name, version)
                        )
            except HubError:
                raise
            except Unavailable:
                raise
            except MendariError as error:  # named without this registry's scratch folder
                raise HubError(f"the agent does not load: {without_folder(error, root)}") from None
            except Exception as error:  # the publisher's content: named, never a 500
                raise HubError(f"the agent does not load ({type(error).__name__})") from None
        if len(str(metadata.get("card_markdown") or "").encode()) > MAX_CARD_BYTES:
            raise HubError(f"the agent's Decision Card is larger than {MAX_CARD_BYTES} bytes")
        try:  # as it is stored and every answer serializes it, first: versions are immutable
            stored = json.dumps(metadata, sort_keys=True)
            to_json(metadata)
        except Exception as error:
            raise HubError(
                f"the agent's metadata cannot be served ({type(error).__name__})"
            ) from None
        published = {
            "namespace": namespace,
            "name": name,
            "version": version,
            "created_at": _now(),
            "archive_sha256": verified.sha256,
            "metadata": stored,
        }
        # The statement can hash the whole row before taking the registry's lock. Whether
        # it is public is decided only under that lock, from the claim as it stands then.
        statement = publications.publication(published, metadata["digest"])
        # Every check that can refuse it, on a reader, before the archive's bytes are written
        # (ADR-0038, point 6): the token, the key's revocation, and the version's row, by its
        # key (published, or deleted and kept as a tombstone: either way immutable). It is the
        # only row that can name the archive: `archive.verify` tied the archive to this agent
        # and version, so no other row's hash is this one's.
        opening = _publish_reads(token, namespace, name, version, verified.key_id, verified.sha256)
        _signer_read(opening)
        with self._db.session(exclusive=False) as db:
            found = found_in(db, opening)
            _refuse_publish(found, token, namespace, name, version, verified.key_id)
            _require_signer(found, own)
            present = bool(found.rows("archive"))
        if not present:  # its bytes before the registry's lock, in a transaction of their own
            self._keep_archive(verified.sha256, data)
        # The version's row and its event under the registry's lock: the checks made again,
        # the archive found by its hash (`_ArchiveGone`, rolled back, where `purge-archives` or
        # a refused publish removed it meanwhile, and kept again once). A publish refused here
        # removes the archive it kept, as its session's own write, where no version that is
        # not deleted needs it (`delete`'s predicate), and then answers.
        for tried in range(2):
            try:
                accepted = None
                # The checks' rows, the archive and the claim in the opening; the version, its
                # counter-signature and their events in one write sent with its COMMIT.
                with self._db.session(exclusive=True, reads=opening.reads) as db:
                    found = found_in(db, opening)
                    try:
                        _refuse_publish(found, token, namespace, name, version, verified.key_id)
                        _require_signer(found, own)
                    except HubError:
                        _drop_refused_archive(db, found, namespace, name, version, verified.sha256)
                        raise
                    if not found.rows("archive"):
                        raise _ArchiveGone
                    claim = found.row("claim")
                    listed = claim is None or claim["status"] == "approved"
                    record_event(
                        db,
                        "agent.submitted",
                        _version_subject(namespace, name, version),
                        {
                            "agent": f"{namespace}/{name}",
                            "version": version,
                            "digest": metadata["digest"],
                            "archive_sha256": verified.sha256,
                            "key_id": verified.key_id,
                            "by": by,
                            # The organization the namespace's claim links it to (None: no
                            # claim), and whether the version was listed when it was published.
                            "org": None if claim is None else claim["org"],
                            "listed": listed,
                        },
                        stored=("versions", published),
                    )
                    writes: list[Write] = [Insert("hub_versions", *laid(published))]
                    if listed:
                        _issue(db, statement)
                    if own is not None and listed:
                        # Listed as it is published: counter-signed with it. A pending namespace's
                        # versions are signed at approval, a refused one's never.
                        accepted, signed = _countersign(db, own, published, by)
                        writes.append(Insert("hub_acceptances", *laid(signed)))
                    db.commit_with(writes, "")
                # Answered from what its transaction wrote, as a read would show it (a version
                # new to the registry has no review and no recall): once it is committed, a busy
                # store can no longer make a published version look refused (ADR-0029).
                return _version_row(published, None, None, listed, accepted)
            except _ArchiveGone:
                if tried:
                    raise StoreBusy(
                        "lock",
                        "the database is busy: the version's archive was removed twice as it "
                        "was published",
                    ) from None
                self._keep_archive(verified.sha256, data)
        raise AssertionError("unreachable")  # pragma: no cover

    def _keep_archive(self, sha256: str, data: bytes) -> None:
        """Keep an archive's bytes by their hash before the registry's lock: an unchained
        transaction of its own (ADR-0038, point 6), its insert sent with its `COMMIT` in one
        round trip (invariant W's (d)), an archive kept already left as it is."""
        with repeatable(), self._db.unchained() as db:
            insert = Insert(
                "hub_archives",
                ("archive_sha256", "data"),
                ((sha256, data),),
                "ON CONFLICT (archive_sha256) DO NOTHING",
                guard=True,
            )
            db.commit_with([insert], "")

    def checkpoint(self, *, previous: Mapping[str, Any] | None = None) -> dict[str, str]:
        """The signed statement of the chain's head today (UTC), for the operator to keep
        where the registry cannot write (`hub/checkpoint.py`). Read-only: nothing is stored or
        chained. It vouches for the chain, so it refuses one that does not verify, and, given
        the `previous` statement, one that no longer holds that statement's head."""
        own = self._confirmed_signer("sign a checkpoint")
        if own is None:
            raise HubError(
                f"this registry has no signing key: set {yank.KEY_ENV} (32 random bytes in "
                "base64) to sign a checkpoint"
            )
        head = None if previous is None else stated_head(previous, own.public_key())
        chain = self.verify(head=head)
        if not chain["ok"]:
            raise HubError(
                f"no checkpoint was signed: the registry's chain does not verify "
                f"({chain['problem']}). A statement of its head would vouch for it",
                409,
            )
        if not chain["events"]:
            raise HubError("no checkpoint was signed: the registry's chain has no event yet", 409)
        return chain_checkpoint.sign(str(chain["head"]), clock.utc_now().date(), own)

    def countersign(
        self, *, by: str, checkpoint: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """Counter-sign every listed version that has no record (LP-19i): those published while
        the registry had no signing key. Never a deleted version, nor one of a pending or
        refused namespace. Run again it signs nothing.

        It signs after the fact, so it trusts nothing it has not checked: it refuses to run on
        a database whose chain does not verify (`verify`: a planted or changed row), and each
        version is checked again from what is stored (`_not_genuine`: its archive, signed by a
        key of its namespace, naming this agent, version and digest). `signed` names the versions
        signed; `skipped` those that failed that check, each with why.

        The chain is unkeyed, so one rewritten whole verifies. Given a `checkpoint` (a statement
        `checkpoint` signed earlier, kept outside the database), the chain must also still hold
        the head it names, or nothing is signed. `events_since_checkpoint` is then how many
        events the chain held after that head when it was checked, which the checkpoint says
        nothing about (None: no checkpoint was given)."""
        own = _signing_key()
        if own is None:
            raise HubError(
                f"this registry has no signing key: set {yank.KEY_ENV} (32 random bytes in "
                "base64) to counter-sign"
            )
        head = None if checkpoint is None else stated_head(checkpoint, own.public_key())
        chain = self.verify(head=head)
        if not chain["ok"]:
            raise HubError(
                f"nothing was counter-signed: the registry's chain does not verify "
                f"({chain['problem']}). Find out why with `mendari registry verify` first: "
                "counter-signing would vouch for rows the registry never accepted",
                409,
            )
        by = _label(by, "who counter-signs", 200)
        signed: list[str] = []
        skipped: list[str] = []
        # Every listed version with no record, its archive and its namespace's keys in the
        # opening (an operator's command, which reads them all); the records and their events
        # in one write sent with its COMMIT (ADR-0038).
        listed = (
            " AND NOT EXISTS (SELECT 1 FROM hub_claims c WHERE c.namespace = v.namespace "
            "AND c.status <> 'approved')"
        )
        opening = Opening().read("waiting", _WAITING + listed)
        _signer_read(opening)
        opening.read(
            "keys",
            "SELECT k.namespace, k.key_id, k.public_pem FROM hub_keys k WHERE k.namespace IN "
            f"(SELECT v.namespace FROM ({_WAITING + listed}) v)",
        )
        with self._db.session(exclusive=True, reads=opening.reads) as db:
            found = found_in(db, opening)
            _require_signer(found, own)
            keys: dict[str, list[dict[str, Any]]] = {}
            for row in found.rows("keys"):
                keys.setdefault(str(row["namespace"]), []).append(row)
            accepted = []
            for version, data in _waiting(found.rows("waiting")):
                why = _not_genuine(version, data, keys.get(str(version["namespace"]), []))
                if why is None:
                    accepted.append(_countersign(db, own, version, by)[1])
                    signed.append(_version_subject(*_key(version)))
                else:
                    skipped.append(f"{_version_subject(*_key(version))}: {why}")
            if accepted:
                db.commit_with([Insert("hub_acceptances", *laid(*accepted))], "")
        return {
            "signed": signed,
            "skipped": skipped,
            "events_since_checkpoint": chain.get("after_checkpoint"),
        }

    def _accepted(
        self, db: Session, where: str, params: tuple[str, ...]
    ) -> dict[tuple[str, str, str], dict[str, Any]]:
        """The counter-signature of each version the clause selects that has one."""
        rows = db.all(f"SELECT * FROM hub_acceptances {where}", params)
        return {_key(row): json.loads(row["record"]) for row in rows}

    def _refuse_existing(self, namespace: str, name: str, version: str) -> None:
        with self._db.session(exclusive=False) as db:
            if db.one(
                "SELECT version FROM hub_versions WHERE namespace = ? AND name = ? AND version = ?",
                (namespace, name, version),
            ):
                raise HubError(
                    f"{namespace}/{name}@{version} is published; versions are immutable", 409
                )

    def _previous_check(self, namespace: str, name: str, version: str) -> dict[str, Any] | None:
        """The measured regression check of the newest version before `version` (`precedence`:
        a release's own pre-release is before it), with its version and whether it is recalled
        since: the gate's baseline. A recalled version stays one, so recalling a good version
        cannot hide a later regression."""
        with self._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT version, metadata FROM hub_versions WHERE namespace = ? AND name = ?",
                (namespace, name),
            )
            recalls = _recalls(db, "WHERE namespace = ? AND name = ?", (namespace, name))
        earlier = []
        for row in rows:
            check = json.loads(row["metadata"]).get("regression")
            if (
                precedence(row["version"]) < precedence(version)
                and isinstance(check, dict)
                and check.get("status") == "measured"
            ):
                earlier.append((precedence(row["version"]), row["version"], check))
        if not earlier:
            return None
        _, found, check = max(earlier, key=lambda item: item[0])
        return {**check, "version": found, "recalled": (namespace, name, found) in recalls}

    def versions(self, namespace: str, name: str, viewer: Viewer = PUBLIC) -> list[dict[str, Any]]:
        with self._db.session(exclusive=False) as db:
            unlisted = self._unlisted(db)
            if not viewer.reads(namespace, unlisted):
                return []
            rows = db.all(
                "SELECT * FROM hub_versions WHERE namespace = ? AND name = ?", (namespace, name)
            )
            reviews = _reviews(db, "WHERE namespace = ? AND name = ?", (namespace, name))
            recalls = _recalls(db, "WHERE namespace = ? AND name = ?", (namespace, name))
            accepted = self._accepted(db, "WHERE namespace = ? AND name = ?", (namespace, name))
        listed = namespace not in unlisted
        return sorted(
            (
                _version_row(
                    r, reviews.get(_key(r)), recalls.get(_key(r)), listed, accepted.get(_key(r))
                )
                for r in rows
            ),
            key=lambda v: precedence(v["version"]),
        )

    def namespace_versions(
        self, namespace: str, viewer: Viewer = PUBLIC, *, limit: int = 5
    ) -> tuple[list[dict[str, Any]], int]:
        """The newest published versions of one namespace the viewer reads, across its agents
        (`limit` at most), and how many it has in all: what a reviewer looks at before deciding
        its claim (LP-19e). Only those rows are read: a version's stored card is up to 1 MB."""
        with self._db.session(exclusive=False) as db:
            unlisted = self._unlisted(db)
            if not viewer.reads(namespace, unlisted):
                return [], 0
            total = db.one(
                "SELECT COUNT(*) AS n FROM hub_versions WHERE namespace = ?", (namespace,)
            )
            rows = db.all(
                "SELECT * FROM hub_versions WHERE namespace = ? "
                "ORDER BY created_at DESC, name DESC, version DESC LIMIT ?",
                (namespace, limit),
            )
            reviews = _reviews(db, "WHERE namespace = ?", (namespace,))
            recalls = _recalls(db, "WHERE namespace = ?", (namespace,))
            accepted = self._accepted(db, "WHERE namespace = ?", (namespace,))
        listed = namespace not in unlisted
        return [
            _version_row(
                r, reviews.get(_key(r)), recalls.get(_key(r)), listed, accepted.get(_key(r))
            )
            for r in rows
        ], int(total["n"]) if total else 0

    def version(
        self, namespace: str, name: str, version: str, viewer: Viewer = PUBLIC
    ) -> dict[str, Any]:
        with self._db.session(exclusive=False) as db:
            row = db.one(
                "SELECT * FROM hub_versions WHERE namespace = ? AND name = ? AND version = ?",
                (namespace, name, version),
            )
            selected = "WHERE namespace = ? AND name = ? AND version = ?"
            reviews = _reviews(db, selected, (namespace, name, version))
            recalls = _recalls(db, selected, (namespace, name, version))
            accepted = self._accepted(db, selected, (namespace, name, version))
            unlisted = self._unlisted(db)
        if row is None or not viewer.reads(namespace, unlisted):
            raise HubError(f"no agent {namespace}/{name}@{version}", 404)
        return _version_row(
            row,
            reviews.get(_key(row)),
            recalls.get(_key(row)),
            namespace not in unlisted,
            accepted.get(_key(row)),
        )

    def archive(self, sha256: str, viewer: Viewer = PUBLIC) -> bytes:
        """An archive's bytes, for a viewer who reads a namespace with a version of it."""
        with self._db.session(exclusive=False) as db:
            row = db.one("SELECT data FROM hub_archives WHERE archive_sha256 = ?", (sha256,))
            unlisted = self._unlisted(db)
            holders = (
                db.all("SELECT namespace FROM hub_versions WHERE archive_sha256 = ?", (sha256,))
                if row is not None and unlisted
                else []
            )
        if row is None or (
            holders and not any(viewer.reads(str(h["namespace"]), unlisted) for h in holders)
        ):
            raise HubError("archive not found", 404)
        return bytes(row["data"])

    def reports(self, namespace: str, name: str, viewer: Viewer = PUBLIC) -> dict[str, Any]:
        """An agent's signed site reports (LP-22f), for a viewer who reads the agent: each
        `verified: true`, with its site, key, ticket and figures, and the count of those
        superseded by a correction."""
        with self._db.session(exclusive=False) as db:
            if not viewer.reads(namespace, self._unlisted(db)):
                return {"reports": [], "superseded": 0}
        listed = self.site_reports(namespace, name)
        return {
            "reports": listed,
            "superseded": sum(1 for report in listed if report["superseded_by"] is not None),
        }

    def _version_to_change(self, namespace: str, name: str, version: str) -> dict[str, Any]:
        """A keyed writer needs only the immutable target before the lock. Its
        complete reviewer view comes from the committed event's boundary."""
        if idempotency.claimed() is None:
            return self.version(namespace, name, version, REVIEWER)
        with self._db.session(exclusive=False) as db:
            row = db.one(
                "SELECT * FROM hub_versions WHERE namespace = ? AND name = ? AND version = ?",
                (namespace, name, version),
            )
        if row is None:
            raise HubError("no such agent version", 404)
        return _version_row(row, listed=False)

    def _at_transition(
        self,
        reference: tuple[str, str],
        by: str,
        kind: str,
        namespace: str,
        name: str,
        version: str,
    ) -> dict[str, Any]:
        """The snapshot for the winning request is bounded by its event too."""

        def read() -> dict[str, Any]:
            with self._db.snapshot() as db:
                at = admin_history.event(db, reference, by, kind)
                return admin_history.version(db, at, namespace, name, version)

        return read_back(read)

    def review(
        self,
        namespace: str,
        name: str,
        version: str,
        *,
        risk_level: int,
        note: str,
        reviewer: str,
    ) -> dict[str, Any]:
        """A registry reviewer's review of one version: the risk level the review found (which
        may differ from the one the publisher declared) and a short note. The newest review of a
        version is the one shown; each is chained."""
        publications.require_version(namespace, name, version)
        found = self._version_to_change(namespace, name, version)
        review_id = secrets.token_hex(8)
        reviewed: dict[str, Any] = {
            "id": review_id,
            "namespace": namespace,
            "name": name,
            "version": version,
            "digest": found["digest"],
            "risk_level": risk_level,
            "reviewer": reviewer,
            "note": note,
            "created_at": _now_ms(),
        }
        opening = Opening().read(
            "ordinal", "SELECT COALESCE(MAX(ordinal), 0) + 1 AS n FROM hub_reviews"
        )
        retry = admin_keys.prepare(opening, "review_version", reviewer, join="ordinal")
        with self._db.session(exclusive=True, reads=opening.reads) as db:
            ordinal = admin_keys.opened(db, opening, retry).row("ordinal")
            reviewed["ordinal"] = int(ordinal["n"]) if ordinal else 1
            reference = record_event(
                db,
                "agent.reviewed",
                _version_subject(namespace, name, version),
                {
                    "review_id": review_id,
                    "agent": f"{namespace}/{name}",
                    "version": version,
                    "digest": found["digest"],
                    "risk_level": risk_level,
                    "declared_risk_level": found["claimed"]["risk"]["level"],
                    "reviewer": reviewer,
                    "note": note,
                },
                stored=("reviews", reviewed),
            )
            admin_keys.commit(db, retry, reference, [Insert("hub_reviews", *laid(reviewed))])
        if retry is not None:
            return self._at_transition(
                reference, reviewer, "agent.reviewed", namespace, name, version
            )
        # Answered from what its transaction wrote: the version as read before, with this review,
        # the newest, in it (ADR-0029: no read after the commit for a busy store to refuse).
        return _with_review(found, reviewed)

    def recalled(self, viewer: Viewer = PUBLIC) -> list[dict[str, Any]]:
        """Every recalled version the viewer reads: agent, version, its yank record and its
        deletion."""
        with self._db.session(exclusive=False) as db:
            recalls = _recalls(db, "", ())
            unlisted = self._unlisted(db)
        return [
            {"agent": f"{ns}/{name}", "version": version, **{"yank": None, "deleted": None, **r}}
            for (ns, name, version), r in sorted(recalls.items())
            if viewer.reads(ns, unlisted)
        ]

    def registry_key(self) -> dict[str, str] | None:
        """The registry's own signing key, as published (None when it has none)."""
        key = self._confirmed_signer("publish its acceptance key")
        return None if key is None else yank.registry_public(key)

    def recall(
        self,
        namespace: str,
        name: str,
        version: str,
        record: Mapping[str, Any] | _RegistryRecall,
        *,
        by: str,
        token: str | None = None,
    ) -> dict[str, Any]:
        """Store a yank record for one version, after checking it: its fields name exactly this
        version (agent, version, digest, archive), its time is now (within `MAX_SKEW_S`), and its
        signature holds with a key of the namespace's (`signer: publisher`) or the registry's
        own (`signer: registry`). A version is recalled once (409)."""
        publications.require_version(namespace, name, version)
        found = self._version_to_change(namespace, name, version)
        expected = {
            "agent": f"{namespace}/{name}",
            "version": version,
            "digest": found["digest"],
            "archive_sha256": found["archive_sha256"],
        }
        own = None
        if isinstance(record, _RegistryRecall):
            if token is not None:
                raise HubError("a publisher must sign its own recall", 403)
            own = record.key
            key_id = yank.registry_public(own)["key_id"]
        else:
            problem = yank.shape_problem(record)
            if problem:
                raise HubError(f"not a yank: {problem}")
            if any(record[field] != value for field, value in expected.items()):
                raise HubError("the yank is not about this version (its agent, digest or archive)")
            when = yank.at(record)
            assert when is not None  # shape_problem checked it
            if abs((clock.utc_now() - when).total_seconds()) > yank.MAX_SKEW_S:
                raise HubError("the yank's time is not now: sign it again")
            if record["signer"] == "registry":
                own = _signing_key("verify a recall")
                if own is None:
                    raise HubError("this registry has no signing key", 409)
                public = own.public_key()
                key_id = yank.registry_public(own)["key_id"]
            else:
                keys = {
                    k["key_id"]: k["public_pem"]
                    for k in self.namespace(namespace, REVIEWER)["keys"]
                }
                key_id = str(record["key_id"])
                if key_id not in keys or key_id in self.revoked_keys(namespace):
                    raise HubError("the yank is signed by a key that is not this namespace's")
                public = archive.load_public_key(keys[key_id].encode())
            problem = yank.problem(record, public, key_id)
            if problem:
                raise HubError(f"the yank does not verify: {problem}")
        opening = _token_read(Opening(), token)  # the publisher's token that sent it, if any
        _withdrawal_read(opening, namespace, name, version)
        if own is not None:
            _signer_read(opening)
        if not isinstance(record, _RegistryRecall) and record["signer"] == "publisher":
            opening.read(
                "revoked", "SELECT key_id FROM hub_key_revocations WHERE key_id = ?", (key_id,)
            )
        retry = admin_keys.prepare(opening, "recall_version", by, join="withdrawal")
        with self._db.session(exclusive=True, reads=opening.reads) as db:
            held = admin_keys.opened(db, opening, retry)
            _still_owned(held, token, namespace)
            if own is not None:
                _require_signer(held, own)
            if held.rows("revoked"):
                raise HubError("the publisher key was revoked before the recall", 409)
            state = held.row("withdrawal")
            assert state is not None
            if state["deleted"]:
                raise HubError(f"{namespace}/{name}@{version} is already deleted", 409)
            if state["recalled"]:
                raise HubError(f"{namespace}/{name}@{version} is already recalled", 409)
            if isinstance(record, _RegistryRecall):
                # Only the winning local ask signs, after the key and withdrawal
                # checks. The signing key was loaded before opening this session.
                signed = yank.sign(
                    agent=expected["agent"],
                    version=version,
                    digest=found["digest"],
                    archive_sha256=found["archive_sha256"],
                    reason=record.reason,
                    severity=record.severity,
                    signer="registry",
                    key=record.key,
                    key_id=key_id,
                )
                problem = yank.problem(signed, record.key.public_key(), key_id)
                if problem:
                    raise HubError(f"the yank does not verify: {problem}")
                record = signed
            stored = {field: record[field] for field in (*yank.FIELDS, "signature")}
            yanked = {
                "namespace": namespace,
                "name": name,
                "version": version,
                "record": json.dumps(stored, sort_keys=True),
                "created_at": _now_ms(),
            }
            reference = record_event(
                db,
                "agent.recalled",
                _version_subject(namespace, name, version),
                {
                    **expected,
                    "severity": record["severity"],
                    "reason": record["reason"],
                    "signer": record["signer"],
                    "key_id": key_id,
                    "by": by,
                },
                stored=("yanks", yanked),
            )
            if state["listed"]:
                _issue(db, publications.withdrawal(yanked, "yank"))
            admin_keys.commit(db, retry, reference, [Insert("hub_yanks", *laid(yanked))])
        if retry is not None:
            return self._at_transition(reference, by, "agent.recalled", namespace, name, version)
        # Answered from what its transaction wrote: the version as read before, recalled.
        return {**found, "yank": json.loads(json.dumps(stored, sort_keys=True))}

    def recall_as_registry(
        self, namespace: str, name: str, version: str, *, reason: str, severity: str, by: str
    ) -> dict[str, Any]:
        """Recall a version with a record the registry signs with its own key
        (`MENDARI_REGISTRY_SIGNING_KEY`; none: 409, and it says so): a reviewer's recall, the
        operator's. `by` is who asked."""
        publications.require_version(namespace, name, version)
        own = self._confirmed_signer("recall")
        if own is None:
            raise HubError(f"this registry has no signing key ({yank.KEY_ENV})", 409)
        return self.recall(namespace, name, version, _RegistryRecall(own, reason, severity), by=by)

    def delete(
        self, namespace: str, name: str, version: str, *, reason: str, by: str
    ) -> dict[str, Any]:
        """Remove a version's archive (what must not be served: content it should never have
        carried), keeping its row and a tombstone; it is never served, and its version never
        published again. The archive's bytes go when no version that is not deleted needs
        them."""
        publications.require_version(namespace, name, version)
        found = self._version_to_change(namespace, name, version)
        deleted_at = _now_ms()
        sha = found["archive_sha256"]
        opening = _withdrawal_read(Opening(), namespace, name, version)
        # A signed archive binds a single agent and version. No new publication
        # can create a different reference to these bytes. Check for an existing
        # shared reference on a reader before the lock (no archive-hash index).
        # A racing deletion can only make this conservative and leave bytes to purge.
        with self._db.session(exclusive=False) as reader:
            shared = reader.one(
                "SELECT 1 FROM hub_versions v LEFT JOIN hub_deletions d "
                "ON d.namespace = v.namespace AND d.name = v.name AND d.version = v.version "
                "WHERE v.archive_sha256 = ? AND d.version IS NULL "
                "AND NOT (v.namespace = ? AND v.name = ? AND v.version = ?) LIMIT 1",
                (sha, namespace, name, version),
            )
        _archive_read(opening, sha)
        # Its tombstone, what needs its archive and whether it is kept in the opening; the
        # tombstone, the archive's removal and its event in one write sent with its COMMIT.
        retry = admin_keys.prepare(opening, "delete_version", by, join="withdrawal")
        with self._db.session(exclusive=True, reads=opening.reads) as db:
            held = admin_keys.opened(db, opening, retry)
            state = held.row("withdrawal")
            assert state is not None
            if state["deleted"]:
                raise HubError(f"{namespace}/{name}@{version} is already deleted", 409)
            tombstone = {
                "namespace": namespace,
                "name": name,
                "version": version,
                "reason": reason,
                "deleted_by": by,
                "created_at": deleted_at,
            }
            removed = shared is None
            writes: list[Write] = [Insert("hub_deletions", *laid(tombstone))]
            if removed and held.rows("archive"):
                writes.append(Delete("hub_archives", ("archive_sha256",), ((sha,),)))
            reference = record_event(
                db,
                "agent.deleted",
                _version_subject(namespace, name, version),
                {
                    "agent": f"{namespace}/{name}",
                    "version": version,
                    "archive_sha256": found["archive_sha256"],
                    "archive_removed": removed,
                    "reason": reason,
                    "by": by,
                },
                stored=("deletions", tombstone),
            )
            if state["listed"] and not state["recalled"]:
                _issue(db, publications.withdrawal(tombstone, "delete"))
            admin_keys.commit(db, retry, reference, writes)
        if retry is not None:
            return self._at_transition(reference, by, "agent.deleted", namespace, name, version)
        # Answered from what its transaction wrote: the version as read before, deleted.
        return {**found, "deleted": {"reason": reason, "at": deleted_at}}

    def purge_archives(self, *, dry_run: bool = False) -> dict[str, list[str]]:
        """The archives no version that is not deleted needs (`mendari registry
        purge-archives`): what a publish whose process died between its archive's write and its
        version's session left (ADR-0038, point 6). Found by a scan on a reader (a hint), each
        keyed there by the agent and version its manifest names (`archive.named`: the one
        version row that can name it), then removed under the registry's lock in sessions of at
        most `PURGE_BATCH`, each by `delete`'s predicate read through that row by its key (no
        scan of `hub_versions` under the lock), so a publish's session sees each archive present
        or missing, never removed between its check and its commit. With `dry_run`, listed
        only. The hashes found (`found`, sorted) and those removed (`removed`: one a publish
        named meanwhile stays, as does one whose bytes name no agent, never written by a
        publish, which verifies an archive before it keeps it)."""
        with self._db.session(exclusive=False, long=True) as db:
            kept = {
                str(r["archive_sha256"]) for r in db.all("SELECT archive_sha256 FROM hub_archives")
            }
            needed = {
                str(r["archive_sha256"])
                for r in db.all(
                    "SELECT v.archive_sha256 FROM hub_versions v LEFT JOIN hub_deletions d ON "
                    "d.namespace = v.namespace AND d.name = v.name AND d.version = v.version "
                    "WHERE d.version IS NULL"
                )
            }
        found = sorted(kept - needed)
        removed: list[str] = []
        if dry_run:
            return {"found": found, "removed": removed}
        keyed: list[tuple[str, str, str, str]] = []
        for sha in found:  # one archive's bytes at a time, on a reader
            with self._db.session(exclusive=False) as db:
                row = db.one("SELECT data FROM hub_archives WHERE archive_sha256 = ?", (sha,))
            if row is None:  # removed meanwhile
                continue
            try:
                agent_id, version = archive.named(bytes(row["data"]))
            except HubError:
                continue
            namespace, _, name = agent_id.partition("/")
            keyed.append((sha, namespace, name, version))
        for start in range(0, len(keyed), PURGE_BATCH):
            batch = keyed[start : start + PURGE_BATCH]
            values = ", ".join("(?, ?, ?, ?)" for _ in batch)
            with self._db.session(exclusive=True) as db:
                gone = db.all(
                    "DELETE FROM hub_archives WHERE archive_sha256 IN (SELECT c.column1 FROM "
                    f"(VALUES {values}) c WHERE NOT EXISTS (SELECT 1 FROM hub_versions v "
                    "WHERE v.namespace = c.column2 AND v.name = c.column3 "
                    "AND v.version = c.column4 AND v.archive_sha256 = c.column1 "
                    "AND NOT EXISTS (SELECT 1 FROM hub_deletions d WHERE "
                    "d.namespace = v.namespace AND d.name = v.name AND d.version = v.version))) "
                    "RETURNING archive_sha256",
                    tuple(value for each in batch for value in each),
                )
            removed.extend(sorted(str(row["archive_sha256"]) for row in gone))
        return {"found": found, "removed": removed}

    def verify(self, *, head: str | None = None, nul_bytes: bool = False) -> dict[str, Any]:
        """Check the chain and the rows it covers. Each event's hash and its order; then every
        namespace, key, token, version, review and counter-signature must be the row its newest
        event hashed (none changed, none removed, none without an event); every archive must
        hash to its name and every version's archive be there; every key's id must be its key's.
        The head (`head`, `events`) is what an outside copy compares, as the chain is unkeyed: a
        writer of the database could rewrite it whole, and only a head kept elsewhere shows it.

        With `head` (a signed checkpoint's, `stated_head`), the chain must also hold an event
        with that hash: a chain rewritten or cut short from before the checkpoint does not.
        `after_checkpoint` then counts the events appended since, which the checkpoint says
        nothing about.

        Asked with `nul_bytes` (`mendari registry verify`, the count of ADR-0034), it also lists
        under that key each version whose archive holds a NUL byte in a file the agent digest
        covers, with the first such file: a version a registry up to 0.3.1 accepted, which every
        client from 0.3.3 refuses. That reads the files of every archive, which `checkpoint` and
        `countersign` do not ask for; it says nothing of the chain."""
        from mendari.hub.log import check_history
        from mendari.log_format import LogRefused

        # Read the chain, the rows, the archives and the signed tree from the same snapshot, each
        # by pages: what is kept of them is named in notes/plans/e7-bounded-verification.md.
        log_problem = None
        with self._db.snapshot(long=True) as db:
            counted = db.one("SELECT COUNT(*) AS n FROM hub_events")
            events = int(counted["n"]) if counted else 0
            # A read-only verifier also opens stores from before the log existed.
            bridge = None
            if db.relations(("hub_log_leaves",)):
                bridge = db.one("SELECT seq FROM hub_log_leaves WHERE leaf = 0")
                if bridge is None or not isinstance(bridge["seq"], int) or bridge["seq"] < 0:
                    return _broken(None, "the registry log has no bridge", events, GENESIS)
            try:
                check_history(db)
            except LogRefused as refused:
                log_problem = f"the registry log does not verify ({refused.code})"
            archives = _Archives(nul_bytes)
            for page in _table_pages(db, "hub_archives", ("archive_sha256", "data"), 1):
                archives.take(page)
            checked = _verified(db, events, archives, head, bridge["seq"] if bridge else None)
            if checked["ok"] and log_problem:
                checked = _broken(None, log_problem, events, checked["head"])
            if not nul_bytes:
                return checked
            return {**checked, "nul_bytes": _nul_byte_versions(db, archives.nul)}

    def head(self) -> dict[str, Any]:
        """The chain's head: how many events, and the last one's hash (published, so a copy kept
        elsewhere can show the chain was not cut short or rewritten)."""
        with self._db.session(exclusive=False) as db:
            last = db.one("SELECT seq, hash FROM hub_events ORDER BY seq DESC LIMIT 1")
            count = db.one("SELECT COUNT(*) AS n FROM hub_events")
        return {
            "events": int(count["n"]) if count else 0,
            "head": last["hash"] if last else GENESIS,
        }

    def latest(self, viewer: Viewer = PUBLIC) -> list[dict[str, Any]]:
        """The newest version (`precedence`) of every agent the viewer reads that is not
        recalled (yanked or deleted), with its namespace's publisher type."""
        with self._db.session(exclusive=False) as db:
            rows = db.all("SELECT * FROM hub_versions")
            unlisted = self._unlisted(db)
            reviews = _reviews(db, "", ())
            recalls = _recalls(db, "", ())
            accepted = self._accepted(db, "", ())
            types = {
                r["name"]: r["publisher_type"]
                for r in db.all("SELECT name, publisher_type FROM hub_namespaces")
            }
        newest: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            if _key(row) in recalls:  # a yanked or deleted version is never the latest
                continue
            if not viewer.reads(row["namespace"], unlisted):
                continue
            item = _version_row(
                row,
                reviews.get(_key(row)),
                listed=row["namespace"] not in unlisted,
                accepted=accepted.get(_key(row)),
            )
            key = (row["namespace"], row["name"])
            if key not in newest or precedence(item["version"]) > precedence(
                newest[key]["version"]
            ):
                newest[key] = item
        return [
            {**item, "publisher_type": types.get(item["namespace"])} for item in newest.values()
        ]


def _migrate(db: Session, found: int) -> AfterDDL | None:
    """Bring the schema of an earlier release (marked `found`) up to this one's, in the schema
    lock, in the transaction that read the mark (`core/db.py`): the tables it alters, before
    the schema's new tables and indexes are made and the fence and the mark are set. Only an
    open told to migrate runs it (ADR-0028).

    1 to 2: the chain's `writer` (the fence's column).
    2 to 3: idempotency keys (ADR-0037): `hub_idempotency` and `hub_idempotency_parts` are new,
    and the schema makes them; nothing is altered.
    3 to 4: open the log on the old head, then attest the listed versions and withdrawals
    under the new writer fence, before the transaction that raises the mark commits."""
    if found >= 4:
        return None
    additions = ("ALTER TABLE hub_events ADD COLUMN writer INTEGER",) if found < 2 else ()
    return AfterDDL(_attest, additions)


def registry_opening(db: Session, initial: Initial | None = None) -> list[tuple[str, str]]:
    """Bind the first signer selected at migration, without inventing a signed head."""
    config = settings.registry_log_settings()
    origin = config.origin or settings.registry_log_origin()
    rows = [("log.origin", origin)]
    signer = _signing_key("establish the registry identity")
    public = None if signer is None else signer.public_key().public_bytes_raw()
    if signer is not None:
        rows.append((identity.ACCEPTANCE, yank.registry_public(signer)["public_key"]))
    if config.key is not None:
        if signer is None or public is None:
            raise MendariError(f"{settings.REGISTRY_LOG_KEY} requires {yank.KEY_ENV}")
        first = verifier_key(origin, config.key)
        if not acceptance.permits_root(signer.public_key(), first):
            raise MendariError("the initial registry log differs from its shipped identity")
        rows.append((identity.EXPECTED, identity.expected(first, public)))
    if config.origin is not None or public is not None:
        identity.separate(
            db, REGISTRY, origin, (config.key, config.next_key), initial=initial, acceptance=public
        )
    return rows


def _first_rows(db: Session, found: int | None, initial: Initial | None) -> list[str]:
    """The registry's public signing commitments. The first head sets `log.root`."""
    if found is not None and found >= 4:
        return []
    rows = registry_opening(db, initial)
    escaped = [(key, value.replace("'", "''")) for key, value in rows]
    values = ", ".join(f"('{key}', '{value}')" for key, value in escaped)
    return [
        f" INSERT INTO hub_meta (key, value) VALUES {values};",
        " INSERT INTO hub_log_leaves (leaf, seq) SELECT 0, COALESCE(MAX(seq), 0) FROM hub_events;",
    ]


def _attest(db: Session) -> None:
    """Chained in order after the bridge. On Postgres the entire insert is one trip,
    with one array per column so even a large registry stays below the parameter limit."""
    statements = publications.at_opening(db)
    if not statements:
        return
    head, created = read_chain_head(db, "hub_events")
    assert head is not None  # a statement always has an older event
    rows = []
    for statement in statements:
        row = _event_values(head, created, statement.subject, statement.kind, statement.payload)
        rows.append(row)
        head = row[5]
    if db.kind == "postgres":
        columns = ", ".join(_HUB_EVENT_COLUMNS)
        db.all(
            f"INSERT INTO hub_events ({columns}) SELECT {columns} FROM unnest("
            "?::text[], ?::text[], ?::text[], ?::text[], ?::text[], ?::text[], ?::integer[]) "
            f"WITH ORDINALITY AS e({columns}, pos) ORDER BY pos",
            [list(values) for values in zip(*rows, strict=True)],
        )
    else:
        for row in rows:
            db.all(_INSERT_EVENT, row)
    keep_head(db, "hub_events", head, created)


# What `verify` reads of a table at a time: its events, and its rows (which hold more: a stored
# card, a signed report's body). An archive is read alone.
_VERIFY_PAGE = 2_000
_VERIFY_BATCH = 500
# The columns `verify` checks of an event: every one but `writer`, which is not hashed and which
# a registry's first releases did not have.
_EVENT_READ = ("seq", "subject", "event", "payload", "created_at", "prev_hash", "hash")


def _table_pages(
    db: Session, table: str, columns: tuple[str, ...], size: int
) -> Iterator[list[dict[str, Any]]]:
    """The `columns` of every row of `table`, `size` rows at a time in its primary key's order.
    On SQLite that is the order of its `rowid`: a primary key that is text may hold NULL there,
    which no later page could follow, and a row planted under one is read all the same."""
    order = ("rowid",) if db.kind == "sqlite" else KEYS[table]
    hidden = tuple(column for column in order if column not in columns)
    select = f"SELECT {', '.join((*columns, *hidden))} FROM {table}"
    return pages(db, select, order, size, hidden=hidden)


@dataclass
class _Archives:
    """The archives `verify` has read, one in memory at a time: their names, whether each one's
    bytes hash to its name and, where asked (`nul_bytes`), the first file the agent digest covers
    that holds a NUL byte, by the name of its archive (ADR-0034). An archive that does not read
    is left to the checks of its hash."""

    nul_bytes: bool
    names: set[str] = field(default_factory=set)
    sound: bool = True
    nul: dict[str, str] = field(default_factory=dict)

    def take(self, page: list[dict[str, Any]]) -> None:
        for row in page:
            name, data = str(row["archive_sha256"]), bytes(row["data"])
            self.names.add(name)
            self.sound &= hashlib.sha256(data).hexdigest() == name
            if self.nul_bytes:
                try:
                    held = nul_byte_files(archive.files_in(data))
                except HubError:
                    continue
                if held:
                    self.nul[name] = held[0]


@dataclass
class _Chain:
    """`verify`'s walk of the events: the hash of the last, how many, where the one that hashes
    to `sought` is (None: not met), and the newest hash the chain holds of each row, by kind and
    by how it names the row."""

    evidence: publications.Evidence
    sought: str | None
    prev: str = GENESIS
    events: int = 0
    sought_at: int | None = None
    rows: dict[str, dict[str, Any]] = field(default_factory=dict)

    def follow(self, page: list[dict[str, Any]]) -> tuple[int, str] | None:
        """Where the chain breaks in `page`, the events after those followed, and why."""
        for event in page:
            seq = int(event["seq"])
            if event["prev_hash"] != self.prev:
                return seq, "an event is missing or out of order"
            digest = _chain_hash(
                self.prev, event["subject"], event["event"], event["payload"], event["created_at"]
            )
            if digest != event["hash"]:
                return seq, "an event was changed"
            self.prev = digest
            self.events += 1
            if self.sought_at is None and digest == self.sought:
                self.sought_at = self.events
            try:
                payload = self.evidence.payload(event)
            except HubError:
                return seq, "a registry statement or its source is invalid"
            if isinstance(payload.get("row"), dict):
                written = payload["row"]
                self.rows.setdefault(written["kind"], {})[written["key"]] = written["sha256"]
        return None


@dataclass
class _Family:
    """The rows of a `kind` held to the hashes the chain holds of them (`chained`, which loses
    each row it names as it is met, so that what is left was removed)."""

    kind: str
    chained: dict[str, Any]
    unchained: set[str] = field(default_factory=set)
    changed: int = 0
    keys_sound: bool = True  # each public key is the one its id names, where the kind has one

    def take(self, page: list[dict[str, Any]], evidence: publications.Evidence) -> None:
        for row in page:
            name = ROWS[self.kind][1](row)
            if name not in self.chained:
                self.unchained.add(name)
            elif self.chained.pop(name) != _row_sha(row):
                self.changed += 1
            evidence.source(self.kind, row)
            if "public_pem" in row:
                self.keys_sound &= _is_its_key(row)

    @property
    def problem(self) -> str | None:
        if self.unchained:
            return f"{len(self.unchained)} of the {self.kind} have no chained event"
        if self.chained:
            return f"{len(self.chained)} of the {self.kind} were removed"
        if self.changed:
            return f"{self.changed} of the {self.kind} changed since their chained event"
        return None


def _is_its_key(row: Mapping[str, Any]) -> bool:
    try:
        named = archive.key_id(archive.load_public_key(str(row["public_pem"]).encode()))
    except HubError:
        return False
    return bool(named == row["key_id"])


@dataclass
class _Versions:
    """Every version's public statements and its archive, once the other rows were read."""

    evidence: publications.Evidence
    archives: set[str]
    stated: bool = True
    archived: bool = True

    def take(self, page: list[dict[str, Any]]) -> None:
        for row in page:
            self.stated &= self.evidence.listed(row)
            self.archived &= (
                str(row["archive_sha256"]) in self.archives or _key(row) in self.evidence.deleted
            )


def _verified(
    db: Session, events: int, archives: _Archives, head: str | None, bridge: int | None
) -> dict[str, Any]:
    """`verify`'s check of the chain and the rows it covers, in its snapshot: `events`, how many
    the chain has; `archives`, those held."""
    evidence = publications.Evidence(bridge)
    chain = _Chain(evidence, head)
    select = f"SELECT {', '.join(_EVENT_READ)} FROM hub_events"
    for page in pages(db, select, ("seq",), _VERIFY_PAGE):
        broken = chain.follow(page)
        if broken is not None:
            return _broken(*broken, events, chain.prev)
    since: dict[str, int] = {}
    if head is not None:
        if chain.sought_at is None:
            return _broken(None, _NOT_THE_CHECKPOINTS, events, chain.prev)
        since = {"after_checkpoint": events - chain.sought_at}
    keys_sound = {}
    for kind, (table, _) in ROWS.items():
        # Every column the chain hashed, as the schema of this mark declares them, never those
        # the table has by now: one added since leaves the rows' hashes as they were.
        family = _Family(kind, chain.rows.pop(kind, {}))
        for page in _table_pages(db, table, COLUMNS[table], _VERIFY_BATCH):
            family.take(page, evidence)
        if family.problem is not None:
            return _broken(None, family.problem, events, chain.prev)
        keys_sound[kind] = family.keys_sound
    versions = _Versions(evidence, archives.names)
    columns = ("namespace", "name", "version", "archive_sha256")
    for page in _table_pages(db, "hub_versions", columns, _VERIFY_BATCH):
        versions.take(page)
    for sound, problem in (
        (
            versions.stated and evidence.complete(),
            "the registry's public statements are incomplete",
        ),
        (archives.sound, "an archive is not the bytes its name hashes"),
        (versions.archived, "a version's archive is missing"),
        (keys_sound["keys"], "a key is not the key its id names"),
        (keys_sound["site_keys"], "a site key is not the key its id names"),  # LP-22d
    ):
        if not sound:
            return _broken(None, problem, events, chain.prev)
    return {"ok": True, "seq": None, "problem": None, "events": events, "head": chain.prev, **since}


def _broken(seq: int | None, problem: str, events: int, prev: str | None) -> dict[str, Any]:
    return {"ok": False, "seq": seq, "problem": problem, "events": events, "head": prev}


def _nul_byte_versions(db: Session, nul: Mapping[str, str]) -> list[dict[str, Any]]:
    """Each version whose archive is held and holds a NUL byte in a file the agent digest
    covers (`nul`, by archive; ADR-0034), in the order of the versions' keys: its agent,
    version, recorded digest and the first such file."""
    found: dict[tuple[str, str, str], dict[str, Any]] = {}

    def take(page: list[dict[str, Any]]) -> None:
        for row in page:
            path = nul.get(str(row["archive_sha256"]))
            if path is not None:
                namespace, name, version = _key(row)
                found[_key(row)] = {
                    "agent": f"{namespace}/{name}",
                    "version": version,
                    "digest": json.loads(row["metadata"]).get("digest"),
                    "path": path,
                }

    if nul:
        columns = ("namespace", "name", "version", "archive_sha256", "metadata")
        for page in _table_pages(db, "hub_versions", columns, _VERIFY_BATCH):
            take(page)
    return [found[key] for key in sorted(found)]


def _key(row: Mapping[str, Any]) -> tuple[str, str, str]:
    return (row["namespace"], row["name"], row["version"])


def _reviews(
    db: Session, where: str, params: tuple[str, ...]
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """The newest review of each version the clause selects."""
    newest: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in db.all(f"SELECT * FROM hub_reviews {where} ORDER BY ordinal", params):
        newest[_key(row)] = row
    return newest


def _recalls(
    db: Session, where: str, params: tuple[str, ...]
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Each recalled version the clause selects: its yank record and its deletion, if any."""
    found: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in db.all(f"SELECT * FROM hub_yanks {where}", params):
        found.setdefault(_key(row), {})["yank"] = json.loads(row["record"])
    for row in db.all(f"SELECT * FROM hub_deletions {where}", params):
        found.setdefault(_key(row), {})["deleted"] = {
            "reason": row["reason"],
            "at": row["created_at"],
        }
    return found


def _version_row(
    row: Mapping[str, Any],
    review: Mapping[str, Any] | None = None,
    recall: Mapping[str, Any] | None = None,
    listed: bool = True,
    accepted: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """A version as every read serves it: what was stored at publish (`describe`: the card the
    registry rendered, never anything the agent carried about itself), and the two groups
    (ADR-0012)."""
    stored = json.loads(row["metadata"])
    served = {
        "namespace": row["namespace"],
        "name": row["name"],
        "id": f"{row['namespace']}/{row['name']}",
        "version": row["version"],
        "published_at": row["created_at"],
        "archive_sha256": row["archive_sha256"],
        # The raw regression check is served only as `checked.regression` (its accuracy as a
        # figure, labelled), never beside it.
        **{k: v for k, v in stored.items() if k != "regression"},
    }
    recall = recall or {}
    regression_of = stored.get("regression")
    return {
        **served,
        # A recall (`hub/yank.py`): the signed record, checked when it was stored, and a deletion.
        "yank": recall.get("yank"),
        "deleted": recall.get("deleted"),
        # False while its namespace's claim is not approved: only its own token and a reviewer
        # read it then (LP-19c).
        "listed": listed,
        "checked": _checked(served, review, regression_of, accepted),
        "claimed": _claimed(served, review),
    }


def _with_review(found: Mapping[str, Any], review: Mapping[str, Any]) -> dict[str, Any]:
    """A version as a read serves it (`_version_row`), `found` before `review` was written, with
    `review` its newest: what a read would serve once the review is committed."""
    return {
        **found,
        "checked": {**found["checked"], "review": _review(found, review)},
        "claimed": _claimed(found, review),
    }


def _review(version: Mapping[str, Any], review: Mapping[str, Any] | None) -> dict[str, Any]:
    """A version's review status: `unreviewed`, or the newest review of exactly its digest."""
    if review is None or review["digest"] != version.get("digest"):
        return {"status": "unreviewed"}
    declared = (version.get("risk") or {}).get("level")
    return {
        "status": "reviewed",
        "risk_level": int(review["risk_level"]),
        # None when the version records no declared level (one stored before it did).
        "matches_declared": None
        if not isinstance(declared, int)
        else int(review["risk_level"]) == declared,
        "reviewer": review["reviewer"],
        "reviewed_at": review["created_at"],
        "note": review["note"],
    }


def _checked(
    version: Mapping[str, Any],
    review: Mapping[str, Any] | None = None,
    regression_of: Any = None,
    accepted: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """What the registry verified or worked out itself, at publish."""
    return {
        # The archive's signature, by this key of the namespace's, over a manifest that lists
        # every file with its SHA-256 (`archive.verify`).
        "signature": {"algorithm": "Ed25519", "key_id": version.get("key_id"), "verified": True},
        "archive_sha256": version.get("archive_sha256"),
        # The digest the signed manifest names, which the agent loaded with, on `engine`.
        "digest": version.get("digest"),
        "engine": version.get("engine"),
        # The registry's release whose bundled agents that engine was chosen against: a puller
        # on another release may run a copy of a bundled agent on the bounded engine.
        "engine_release": version.get("engine_release"),
        # Rendered here from the files the digest covers, never the uploaded card.
        "card": "rendered",
        # Derived by the code from the manifest's provenance: it only ever lowers a claim.
        "status_label": version.get("status_label"),
        "review": _review(version, review),
        # Worked out here on the publisher's own test set (`hub/regression.py`): a regression
        # check against the earlier version, never a ranking. None: published without it.
        "regression": _regression(regression_of),
        # The registry's counter-signature (`hub/acceptance.py`), written when the version
        # became listed: the signed record, or None (no signing key then, or never listed).
        "accepted": None if accepted is None else dict(accepted),
    }


def _regression(stored: Any) -> dict[str, Any] | None:
    """A version's regression check as served, its accuracy as k of n (`figures.counted`)."""
    if not isinstance(stored, dict):
        return None
    shown = {
        k: stored.get(k) for k in ("label", "status", "reason", "compared_with", "regressions")
    }
    measured = stored.get("summary") if stored.get("status") == "measured" else None
    if isinstance(measured, dict):
        question = measured.get("questions", {}).get(measured.get("primary"), {})
        shown["test_set"] = measured.get("dataset")
        shown["accuracy"] = figures.guarded(
            lambda: figures.counted(question.get("accuracy"), question.get("n"))
        )
        shown["rows"] = stored.get("rows")
    return shown


def _claimed(version: Mapping[str, Any], review: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """What the publisher says about the agent, as its manifest says it: not checked."""
    risk = version.get("risk")
    risk = risk if isinstance(risk, dict) else {}
    return {
        "publisher": version.get("claimed_publisher"),
        "risk": {
            "level": risk.get("level"),
            "category": risk.get("category"),
            "declared_by": "publisher",
            # Whether a registry review found the same level (None until one does).
            "confirmed": _review(version, review).get("matches_declared"),
        },
        "license": version.get("license"),
        "summary": version.get("summary"),
    }


def _unknown_names(report: SiteReportV1, names: Mapping[str, Any], primary: Any) -> str | None:
    """What in a site's report the published agent does not name (a kind of name, never the
    name itself: it would be echoed to whoever sent it), or None."""
    questions: Mapping[str, list[str]] = names.get("questions") or {}
    slots: Mapping[str, Mapping[str, str]] = names.get("slots") or {}
    composites: Mapping[str, Mapping[str, list[str]]] = names.get("members") or {}
    if report.primary != primary:
        return "a primary question"
    for key, counted in report.questions.items():
        labels = questions.get(key)
        if labels is None:
            return "a question"
        # Every label is a row and a column: a missing one is a cell the site left out.
        if set(counted.confusion) != set(labels):
            return "a label"
        if any(set(row) != set(labels) for row in counted.confusion.values()):
            return "a label"
    for item in report.decisions.critical:
        if item.label not in questions.get(item.question, ()):
            return "a critical label"
    for slot, provider in report.providers.items():
        if slots.get(slot, {}).get(provider.variant) != provider.type:
            return "a provider slot or variant"
        declared = composites.get(slot, {}).get(provider.variant, [])
        listed = composite_members(provider)
        if listed is not None and listed != declared:
            return "a composite member"
    return None


# At most this many of an invalid agent's problems are named in a refusal; the rest are counted.
MAX_NAMED_PROBLEMS = 5


def _refuse_invalid(agent: Agent) -> None:
    """A `HubError` naming what the one validation function finds wrong with an agent the
    publisher sent (`validation.problems`: its kind, file, place and line, never a case's
    text); nothing otherwise."""
    from mendari.evals.validation import problems

    found = problems(agent)
    if not found:
        return
    named = "; ".join(problem.text for problem in found[:MAX_NAMED_PROBLEMS])
    more = len(found) - MAX_NAMED_PROBLEMS
    rest = f"; and {more} more" if more > 0 else ""
    raise HubError(f"the agent is not valid (`mendari validate`): {named}{rest}")


def describe(agent: Agent, verified: archive.Verified) -> dict[str, Any]:
    """What the registry shows and searches: from the files the agent's digest covers, never from
    what it carries about itself (the uploaded card, benchmark and leaderboard, ADR-0012)."""
    from mendari.core.card import render_card

    m = agent.manifest
    return {
        "format": VERSION_FORMAT,
        "agent_name": m.name,
        "summary": " ".join(m.summary.split()),
        "license": m.license,
        "claimed_publisher": {"name": m.publisher.name, "type": m.publisher.type},
        # Derived from the manifest's `card.provenance` (`core/status.py`): an agent only ever
        # lowers what it claims here.
        "status_label": agent.status_label,
        "risk": {"level": int(m.risk.level), "category": m.risk.category},
        "questions": sorted(m.questions),
        "primary": m.policy.primary,
        # The only names a site's report may use (`add_report`): questions and their labels,
        # provider slots with their variants and types, and each composite variant's members
        # in order (its model lists them, and a failed one names itself in an error).
        "names": {
            "questions": {key: m.labels(key) for key in m.questions},
            "slots": {
                slot: {variant: v.type for variant, v in provider.variants.items()}
                for slot, provider in m.providers.items()
            },
            "members": {
                slot: {
                    variant: list(members)
                    for variant, v in provider.variants.items()
                    if v.type in JOINERS
                    and isinstance(members := (v.model_extra or {}).get("members"), dict)
                    # YAML reads a key like 2024-01-01 as a date: such a composite never runs
                    and all(isinstance(member, str) for member in members)
                }
                for slot, provider in m.providers.items()
            },
            # Each composite variant's members' provider types, in order (LP-22e): what a
            # ticket's configuration is checked against to tell a local one from a remote one.
            "member_types": {
                slot: {
                    variant: [
                        str(member.get("type"))
                        for member in members.values()
                        if isinstance(member, dict)
                    ]
                    for variant, v in provider.variants.items()
                    if v.type in JOINERS
                    and isinstance(members := (v.model_extra or {}).get("members"), dict)
                }
                for slot, provider in m.providers.items()
            },
        },
        "standards": sorted(
            [
                *(["FHIR R4"] if m.inputs.fhir else []),
                *([f"CDS Hooks {m.cds_hooks.hook}"] if m.cds_hooks else []),
            ]
        ),
        "digest": agent.digest,
        "key_id": verified.key_id,
        # The engine its pullers run it on (ADR-0009): a copy of a bundled agent of this
        # registry's release keeps the maintained one; every other agent runs bounded.
        "engine": "bounded" if agent.bounded else "maintained",
        "engine_release": __version__,
        "card_markdown": render_card(agent, report=None, board=None, rendered_by="registry"),
    }


# -- the HTTP API ---------------------------------------------------------------------------------


MAX_REPORT_BYTES = 2_000_000


class PublisherTypeRequest(BaseModel):
    publisher_type: PublisherType


class ReviewRequest(BaseModel):
    risk_level: int = Field(ge=0, le=4)
    # Chained for good and shown on the Hub: a short line about the agent, never case text.
    note: str = Field(default="", max_length=300)

    @field_validator("note")
    @classmethod
    def _one_printable_line(cls, note: str) -> str:
        """No control, format or separator character (C0, C1, bidirectional overrides, line and
        paragraph separators): the note reads as the characters it holds."""
        if unshown(note):
            raise ValueError("a review note is one line of printable text")
        if note and not note.strip():
            raise ValueError("a review note is not only spaces")
        return note


class YankRequest(BaseModel):
    # A publisher's signed record (`hub/yank.py`), or an administrator's reason and severity.
    record: dict[str, Any] | None = None
    reason: str | None = Field(default=None, min_length=1, max_length=yank.MAX_REASON)
    severity: yank.Severity | None = None

    @field_validator("reason")
    @classmethod
    def _reason_is_a_line(cls, reason: str | None) -> str | None:
        why = None if reason is None else yank.printable_line(reason, yank.MAX_REASON)
        if why:
            raise ValueError(f"a reason is {why}")
        return reason


class DeleteRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=yank.MAX_REASON)

    @field_validator("reason")
    @classmethod
    def _reason_is_a_line(cls, reason: str) -> str:
        why = yank.printable_line(reason, yank.MAX_REASON)
        if why or not reason.strip():
            raise ValueError(f"a reason is {why or 'not only spaces'}")
        return reason


Small = TypeVar("Small", bound=BaseModel)
# A review, a recall or a deletion: a valid one is under 2 KB.
MAX_SMALL_BYTES = 16_000


def _body_of(model: type[BaseModel]) -> dict[str, Any]:
    """The request body a route reads itself, for its OpenAPI description."""
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": model.model_json_schema()}},
        }
    }


class SignedRecordRequest(BaseModel):
    """A site's signed record (`hub/site_signing.py`): a ticket request or a withdrawal."""

    record: dict[str, Any]


class KeyRequest(BaseModel):
    public_pem: str = Field(min_length=40, max_length=2000)


class PublisherKey(BaseModel):
    """One of a namespace's publisher keys, as `GET /v1/namespaces/{namespace}` lists it."""

    key_id: str
    public_pem: str
    created_at: str
    revoked_at: str | None = Field(
        description="When the operator revoked the key (`mendari registry revoke-key`), null "
        "while it is live. A revoked key signs nothing after that time: trust it only for what "
        "was published or signed before it."
    )


class NamespaceAnswer(BaseModel):
    """A namespace as `GET /v1/namespaces/{namespace}` answers it (described, not enforced)."""

    name: str
    publisher_type: str
    display_name: str
    created_at: str
    keys: list[PublisherKey]
    listed: bool
    claim: dict[str, Any] | None
    agents: list[str] = Field(title="Agents")


# The key route's body, described by reference as FastAPI would (`_registry_app` adds the schema).
_KEY_REQUEST_BODY = {
    "requestBody": {
        "required": True,
        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/KeyRequest"}}},
    }
}


# The registry answers JSON and archives, never a page: its CSP loads nothing and no one frames
# it. With the engine's own (`server/headers.py` `SECURITY_HEADERS`).
REGISTRY_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
REGISTRY_HEADERS = {
    **SECURITY_HEADERS,
    "Content-Security-Policy": REGISTRY_CSP,
    "Cross-Origin-Embedder-Policy": "require-corp",
    "Cache-Control": "no-store",
}
# The one answer that is not JSON or an archive: an agent's evaluation badge (`hub/badge.py`),
# an image a README on any site shows. So it alone may be kept for a few minutes by whoever
# fetched it (a browser, a README's image proxy) and may be embedded by another site's page;
# and, opened by itself, it is a document of no origin that runs nothing (`sandbox`). Every other
# header is the registry's own. It names no reader and sets no cookie: nothing tells one request
# for it from another but the address the rate is counted by, as for every read.
BADGE_MAX_AGE_S = 300
BADGE_HEADERS = {
    "Content-Security-Policy": f"{REGISTRY_CSP}; sandbox",
    "Cross-Origin-Resource-Policy": "cross-origin",
    "Cache-Control": f"public, max-age={BADGE_MAX_AGE_S}",
}
BADGE_TYPE = "image/svg+xml"
REGISTRY_RATES: dict[str, Rate] = {
    "registry_read": Rate(600, 60, 200),  # per address
    "registry_write": Rate(120, 3600, 30),  # per namespace, or address without a token
    "registry_report": Rate(60, 3600, 10),  # a site's report, per namespace
    # A site's ticket requests and withdrawals (LP-22e): per address before the signature is
    # checked, and per site key after.
    "registry_ticket": Rate(60, 3600, 10),
    "registry_ticket_key": Rate(20, 3600, 5),
}
# The paths `_rate_class` sorts by: a site's reports, and its ticket requests and withdrawals.
_REPORTS = re.compile(r"^/v1/agents/[^/]+/[^/]+/[^/]+/reports\Z")
_TICKETS = re.compile(r"^/v1/tickets(?:/[^/]+/withdraw)?\Z")


def _answer_headers(request: Request) -> dict[str, str]:
    """The headers every answer carries: `REGISTRY_HEADERS`, and HSTS but on this machine
    (browsers ignore it over plain http)."""
    if is_local_host(request.url.hostname):
        return REGISTRY_HEADERS
    return {**REGISTRY_HEADERS, "Strict-Transport-Security": HSTS}


def registry_limit_settings() -> LimitSettings:
    """From `MENDARI_REGISTRY_RATE_LIMITS`: a mode (`on` unless set, `log`, `off`), then
    overrides of `REGISTRY_RATES` in the engine's syntax (`registry_read=1200/min:300`)."""
    raw = os.environ.get("MENDARI_REGISTRY_RATE_LIMITS", "").strip()
    mode, rates = "on", dict(REGISTRY_RATES)
    for item in (part.strip() for part in raw.split(",") if part.strip()):
        name, sep, value = item.partition("=")
        if not sep and item.lower() in ("on", "log", "off"):
            mode = item.lower()
        elif sep and name.strip() in REGISTRY_RATES:
            try:
                rates[name.strip()] = parse_rate(value.strip(), name.strip())
            except Unavailable:
                raise
            except MendariError as error:
                raise MendariError(
                    str(error).replace("MENDARI_RATE_LIMITS", "MENDARI_REGISTRY_RATE_LIMITS")
                ) from None
        else:
            raise MendariError(
                "MENDARI_REGISTRY_RATE_LIMITS: a mode (on, log or off), then overrides of "
                f"{', '.join(REGISTRY_RATES)} such as registry_write=240/h:40"
            )
    return LimitSettings(mode=cast(Literal["on", "log", "off"], mode), rates=rates)


def _rate_class(request: Request, known: Callable[[str], str | None]) -> tuple[str, str]:
    """A request's limit and its bucket's key: reads per address; writes and reports per
    namespace when the token is one the registry issued (`known`: its bucket), else per
    address, so made-up tokens share their sender's bucket. Per
    namespace, not per token: a namespace that mints a token gains no budget (LP-19d)."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return "registry_read", f"ip:{client_ip(request)}"
    header = request.headers.get("authorization", "")
    token = header.removeprefix("Bearer ").strip() if header.startswith("Bearer ") else ""
    key = (known(token) if token else None) or f"ip:{client_ip(request)}"
    # The path as the registry's routes see it: under a mount (LP-19d) without the mount's.
    root = str(request.scope.get("root_path", ""))
    path = str(request.scope["path"])
    path = path[len(root) :] if root and path.startswith(root) else path
    if _TICKETS.match(path):  # a site signs, it has no token: per address
        return "registry_ticket", f"ip:{client_ip(request)}"
    kind = "registry_report" if _REPORTS.match(path) else "registry_write"
    return kind, key


RETIRED_ADMIN_TOKEN = "MENDARI_REGISTRY_ADMIN_TOKEN"  # read by nothing since LP-19g
_RETIRED_ADMIN_NOTE = (
    "%s is set but no longer used (LP-19g): nothing publishes, claims, reviews, recalls or "
    "deletes with a shared token. A publisher mints an owned token (`mendari registry token`, or "
    "the Access view under the engine); the operator claims, approves, sets publisher types, "
    "reviews, recalls and deletes with `mendari registry claim|approve|refuse|publisher-type|"
    "review|recall|delete`. Unset it."
)


def create_registry_app(
    target: str | Path | None = None,
    *,
    migrate_url: str | None = None,
    store: RegistryStore | None = None,
) -> FastAPI:
    """The registry's app, on a store it opens at `target`, or on one it is given (`store`:
    the engine mounts the registry on the store its own routes use, LP-19d). An app on a given
    store never closes it, and serves no page of its own (FastAPI's `/docs`, `/redoc` and
    `/openapi.json`): whoever mounts it describes its routes. It holds no shared secret: a
    write is a namespace's own publisher's, by an owned token (LP-19g)."""
    if os.environ.get(RETIRED_ADMIN_TOKEN, "").strip():
        logger.warning(_RETIRED_ADMIN_NOTE, RETIRED_ADMIN_TOKEN)
    if store is not None:
        return _registry_app(store, owned=False)
    if target is None:
        raise MendariError("a registry needs a database, or a store")
    app = _registry_app(RegistryStore(target, migrate_url=migrate_url), owned=True)
    # A body arrives within its bound, its largest an archive's at the floor of a slow link (400
    # s; innermost, as the engine's mount adds its own: a 408 raised through the middleware above
    # would be a 500). Its routes cap their own bodies' bytes. No engine setting (the decision
    # deadline) is read: a registry served on its own has none.
    within_s = archive.MAX_ARCHIVE_BYTES / BODY_FLOOR_BYTES_PER_S
    app.user_middleware.append(Middleware(BodyCap, limit=None, within_s=within_s))
    return app


def _refused_writes(error: WritesRefused) -> JSONResponse:
    """A write this registry cannot make (ADR-0028), as a 503 that says why: not the caller's
    fault, and another instance may take it."""
    return JSONResponse({"error": type(error).__name__, "detail": str(error)}, 503)


def _busy(error: StoreBusy) -> JSONResponse:
    """A wait on the registry's database that ran out (ADR-0029), as the engine answers one: a
    503 with a `Retry-After` drawn between 1 and 3 s, and `store.busy` in the security log, when
    nothing of the request was kept, so trying again is safe; else `PartlyDone`, with no
    `Retry-After` (`server/errors.py` `answered`)."""
    log_busy(error)
    shown = answered(error)
    body = {"error": type(shown).__name__, "detail": str(shown)}
    return JSONResponse(body, 503, headers=retry_headers(shown))


def _registry_app(store: RegistryStore, *, owned: bool) -> FastAPI:
    from mendari.hub.log import RegistryLog, add_log_routes

    registry_log = RegistryLog(store)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        registry_log.start()
        try:
            yield
        finally:
            registry_log.stop()
            if owned:
                store.close()

    pages: dict[str, Any] = (
        {} if owned else {"docs_url": None, "redoc_url": None, "openapi_url": None}
    )
    # FastAPI's own telemetry off, as in the engine (`core/telemetry.py`): its spans would
    # carry each request's raw path and query.
    app = FastAPI(
        title="Mendari Hub registry",
        version=__version__,
        lifespan=lifespan,
        **pages,
        **FASTAPI_ARGUMENTS,
    )
    app.state.registry_log = registry_log
    limiter = Limiter(store, registry_limit_settings())
    evaluation_page.hub_url()  # a Hub address that is not one stops the registry here, not later
    described = app.openapi

    def openapi() -> dict[str, Any]:
        """FastAPI's description, with the key route's body (read by the route itself, so
        FastAPI does not list its model) among the schemas it references."""
        schema = described()
        schemas = schema.setdefault("components", {}).setdefault("schemas", {})
        schemas.setdefault("KeyRequest", KeyRequest.model_json_schema())
        return schema

    app.openapi = openapi  # type: ignore[method-assign]

    def publisher_namespace(token: str, *, used: bool = False) -> str | None:
        """The namespace an owned token publishes to, while it is neither revoked nor expired;
        None for any other token (LP-19g). `used` notes the day the token was used, for a
        request it was let through on."""
        owned = store.publisher(token)
        if owned is None:
            return None
        if used:
            store.token_used(owned["id"])
        return owned["namespace"]

    def publishes_to(token: str, namespace: str) -> bool:
        owned = store.publisher(token)
        if owned is None or owned["namespace"] != namespace:
            return False
        store.token_used(owned["id"])
        return True

    def known(token: str) -> str | None:
        """The write bucket of a token the registry issued (its namespace's); None for any
        other, which shares its sender's address's bucket."""
        namespace = publisher_namespace(token)
        return None if namespace is None else f"namespace:{namespace}"

    @app.exception_handler(StoreBusy)
    async def _store_busy(request: Request, error: StoreBusy) -> JSONResponse:
        """A route's wait on the database that ran out: a 503 to try again, never a 500."""
        response = _busy(error)
        response.headers.update(_answer_headers(request))
        return response

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, error: Exception) -> JSONResponse:
        """An error no handler names: a 500 with nothing of the error, and the headers every
        answer carries, HSTS included (Starlette answers it outside the middleware)."""
        body = {"error": "InternalError", "detail": "internal error"}
        return JSONResponse(body, 500, headers=_answer_headers(request))

    @app.middleware("http")
    async def _limits_and_headers(request: Request, call_next: Any) -> Response:
        """A write while the store writes nothing (ADR-0028: an older schema not migrated, or a
        newer release's fence) is a 503 before anything else; then the rate (no body read,
        nothing stored for a refused request), then every answer's headers, refusals and errors
        included."""
        refused = None
        response: Response
        writes_refused = store.writes_refused
        if not path_is_whole(request):  # a path no route holds, read as another (`path_is_whole`)
            response = JSONResponse({"detail": "Not Found"}, 404)
        elif writes_refused is not None and request.method not in ("GET", "HEAD", "OPTIONS"):
            response = _refused_writes(writes_refused)
        else:
            try:
                if limiter.on:  # database work, off the event loop
                    refused = await run_in_threadpool(
                        lambda: limiter.hit(*_rate_class(request, known))
                    )
                if refused is None:
                    # What the route commits is recorded (`core/db.py` `keeping`), so a busy
                    # store it meets after is never answered as one that kept nothing.
                    with keeping():
                        response = await call_next(request)
                    if (
                        registry_log.config.key is not None
                        and request.method in ("POST", "PUT", "PATCH", "DELETE")
                        and 200 <= response.status_code < 300
                    ):
                        await run_in_threadpool(registry_log.after_write)
                else:
                    response = _rate_limited(refused)
            except WritesRefused as error:  # a limit's bucket is a write
                response = _refused_writes(error)
            except StoreBusy as error:  # a limit's bucket waits on the database too
                response = _busy(error)
        for name, value in _answer_headers(request).items():
            response.headers[name] = value
        if getattr(request.state, "badge", False):  # the badge's route answered: its headers
            for name, value in BADGE_HEADERS.items():
                response.headers[name] = value
        return response

    def _rate_limited(refused: Any) -> Response:
        return JSONResponse(
            {"error": "RateLimited", "detail": f"too many requests ({refused.limit})"},
            429,
            headers={"Retry-After": str(refused.retry_after)},
        )

    @app.exception_handler(WritesRefused)
    async def _writes_refused(_: Request, error: WritesRefused) -> JSONResponse:
        return _refused_writes(error)

    @app.exception_handler(HubError)
    async def _hub_error(_: Request, error: HubError) -> JSONResponse:
        return JSONResponse({"error": "HubError", "detail": str(error)}, error.status)

    @app.exception_handler(RequestValidationError)
    async def _invalid_request(_: Request, error: RequestValidationError) -> JSONResponse:
        """FastAPI's 422 without the `input` and `ctx` it would echo (a report can carry what
        a site meant to keep, and NaN in it made the echo a 500), and with mapping keys, which
        are data, left out of the location."""
        problems = [
            {"type": e.get("type"), "loc": where(e.get("loc", ())), "msg": e.get("msg")}
            for e in error.errors()
        ]
        return JSONResponse({"detail": problems[:20]}, 422)

    def bearer(request: Request) -> str:
        header = request.headers.get("authorization", "")
        scheme, _, value = header.partition(" ")
        return value.strip() if scheme.lower() == "bearer" else ""

    def require_publisher(request: Request, namespace: str) -> None:
        token = bearer(request)
        if not token or not publishes_to(token, namespace):
            raise HTTPException(403, f"a token for namespace {namespace!r} is required")

    def actor(request: Request) -> str:
        """Who a checked request acts as, as the chain names them: a token by its id
        (`token:<id>`, never the token)."""
        return f"token:{token_id(bearer(request))}"

    def viewer_of(request: Request) -> Viewer:
        """Who reads: a namespace's own token, or the public (no token, or one that is unknown,
        revoked or expired). Reviewers read through the engine's routes, never here. A read
        never notes a token as used."""
        token = bearer(request)
        if not token:
            return PUBLIC
        return Viewer(namespace=publisher_namespace(token))

    add_log_routes(app, registry_log, viewer_of)

    @app.get("/v1/chain/head")
    def chain_head() -> dict[str, Any]:
        """The chain's head (`events`, `head`): kept elsewhere, it shows a later chain was not cut
        short or rewritten, which the unkeyed chain cannot show by itself."""
        return store.head()

    @app.get("/v1/health")
    def health() -> dict[str, Any]:  # the listed agents, whoever asks
        return {
            "status": "ok",
            "version": __version__,
            "storage": store.backend,
            "agents": len(store.latest()),
        }

    @app.post("/v1/namespaces/{namespace}/keys", status_code=201, openapi_extra=_KEY_REQUEST_BODY)
    async def add_key(request: Request, namespace: str) -> dict[str, str]:
        """Register a publisher key: its body read only once the token is the namespace's, and
        at most `MAX_SMALL_BYTES` (a body FastAPI parses is read before the route runs)."""
        await run_in_threadpool(require_publisher, request, namespace)
        body = await small_body(request, KeyRequest)
        key_id = await run_in_threadpool(
            store.add_key, namespace, body.public_pem, by=actor(request), token=bearer(request)
        )
        return {"namespace": namespace, "key_id": key_id}

    @app.get(  # described by its model; answered as the store reads it
        "/v1/namespaces/{namespace}",
        response_model=None,
        responses={200: {"model": NamespaceAnswer, "description": "The namespace and its keys"}},
    )
    def namespace(request: Request, namespace: str) -> dict[str, Any]:
        viewer = viewer_of(request)
        found = store.namespace(namespace, viewer)
        agents = sorted(p["id"] for p in store.latest(viewer) if p["namespace"] == namespace)
        return {**found, "agents": agents}

    @app.put("/v1/agents/{namespace}/{name}/{version}", status_code=201)
    async def publish(request: Request, namespace: str, name: str, version: str) -> dict[str, Any]:
        await run_in_threadpool(require_publisher, request, namespace)
        if not _NAME.match(name) or not _VERSION.match(version):
            raise HubError("not an agent name and version")
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > archive.MAX_ARCHIVE_BYTES:
                raise HTTPException(413, "the archive is too large")
        # Off the event loop: a publish runs the regression check, up to its time limit. The
        # token is checked again as the version is written: it may be revoked meanwhile.
        return await run_in_threadpool(
            store.publish,
            namespace,
            name,
            version,
            bytes(body),
            by=actor(request),
            token=bearer(request),
        )

    async def small_body(request: Request, model: type[Small]) -> Small:
        """A small JSON body, read only after its sender was checked and at most
        `MAX_SMALL_BYTES` (a body FastAPI parses for a route is read before the route runs)."""
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_SMALL_BYTES:
                raise HTTPException(413, "the body is too large")
        try:
            parsed = from_json(bytes(body), allow_inf_nan=False)
        except ValueError:
            problem = {"type": "json_invalid", "loc": ("body",), "msg": "the body is not JSON"}
            raise RequestValidationError([problem]) from None
        try:
            return model.model_validate(parsed)
        except ValidationError as error:
            raise RequestValidationError(error.errors()) from None

    @app.post(
        "/v1/agents/{namespace}/{name}/{version}/yank",
        status_code=201,
        openapi_extra=_body_of(YankRequest),
    )
    async def recall(request: Request, namespace: str, name: str, version: str) -> dict[str, Any]:
        """Recall a version: the namespace's publisher sends a `mendari.yank/1` record it signed
        with one of the namespace's keys (`mendari yank`). The private record is chained as
        `agent.recalled`. A listed version also gets a public `agent.yanked` statement, once.
        The registry's own recall, signed with its key, is a reviewer's (under the engine)
        or the operator's (`mendari registry recall`)."""
        await run_in_threadpool(require_publisher, request, namespace)
        body = await small_body(request, YankRequest)
        if body.record is None:
            raise HubError("a publisher's recall is a record signed with a namespace key")
        if body.record.get("signer") != "publisher":
            raise HubError("a publisher's recall is signed by the publisher")
        # Checked above: the namespace's own publisher.
        recalled = await run_in_threadpool(
            store.recall,
            namespace,
            name,
            version,
            body.record,
            by=actor(request),
            token=bearer(request),
        )
        return await run_in_threadpool(served, recalled, REVIEWER)

    @app.get("/v1/registry-key")
    def registry_key() -> dict[str, str]:
        """The registry's own public key, which signs the recalls it makes."""
        published = store.registry_key()
        if published is None:
            raise HubError("this registry has no signing key", 404)
        return published

    @app.get("/v1/yanks")
    def yanks(request: Request) -> list[dict[str, Any]]:
        """Every recalled version: its signed yank record and its deletion, if any. From LP-18e
        a running server checks the agents it pulled against this list."""
        return store.recalled(viewer_of(request))

    @app.get("/v1/agents/{namespace}/{name}", name="agent")
    def agent(request: Request, namespace: str, name: str) -> dict[str, Any]:
        """An agent: its versions, the recalled ones apart, and its newest version that is not
        recalled (`latest`, null when every version is)."""
        viewer = viewer_of(request)
        versions = store.versions(namespace, name, viewer)
        if not versions:
            raise HubError(f"no agent {namespace}/{name}", 404)
        live = [v for v in versions if v["yank"] is None and v["deleted"] is None]
        return {
            "id": f"{namespace}/{name}",
            "versions": [v["version"] for v in live],
            "recalled": [
                {"version": v["version"], "yank": v["yank"], "deleted": v["deleted"]}
                for v in versions
                if v not in live
            ],
            "latest": served(live[-1], viewer) if live else None,
        }

    @app.get("/v1/agents/{namespace}/{name}/tickets", name="agent_tickets")
    def agent_tickets(request: Request, namespace: str, name: str) -> dict[str, Any]:
        """An agent's tickets by verified site, version and digest, and configuration: how many
        were reported, are unreported (open or expired) and were withdrawn (LP-22e). No
        commitment and no secret is served."""
        return {"id": f"{namespace}/{name}", "tickets": store.agent_tickets(namespace, name)}

    @app.get("/v1/agents/{namespace}/{name}/site-evidence", name="agent_site_evidence")
    def agent_site_evidence(request: Request, namespace: str, name: str) -> dict[str, Any]:
        """What sites' signed reports say of an agent (`mendari.site-evidence/1`, LP-22g): per
        version and digest, and configuration, each site's k of n, then the pooled figures and
        the homogeneity test, worked out on read from the verified counts. Never part of a
        rank."""
        if not store.versions(namespace, name, viewer_of(request)):
            raise HubError("no such agent", 404)
        return site_evidence.evidence(store, namespace, name)

    @app.get("/v1/agents/{namespace}/{name}/reports/{report_id}")
    def signed_report(
        request: Request, namespace: str, name: str, report_id: str
    ) -> dict[str, Any]:
        """One signed site report as received (LP-22f): the site's signed record, to check
        against the site's key (`GET /v1/sites/{id}`)."""
        with store._db.session(exclusive=False) as db:
            if not viewer_of(request).reads(namespace, store._unlisted(db)):
                raise HubError("no such report", 404)
        return store.signed_report(namespace, name, report_id)

    @app.get("/v1/agents/{namespace}/{name}/reports")
    def reports(request: Request, namespace: str, name: str) -> dict[str, Any]:
        """Each site's shared results, version by version (unverified until sites sign them)."""
        viewer = viewer_of(request)
        if not store.versions(namespace, name, viewer):
            raise HubError(f"no agent {namespace}/{name}", 404)
        return {"id": f"{namespace}/{name}", **store.reports(namespace, name, viewer)}

    # Each is registered before `/{version}`, which would read its last part as one.
    @app.get("/v1/agents/{namespace}/{name}/evaluation", name="agent_evaluation")
    def agent_evaluation(
        request: Request, namespace: str, name: str, version: str | None = None
    ) -> dict[str, Any]:
        """An agent's published evaluation (`mendari.agent-evaluation/1`), which the Agent Hub
        shows as the agent's evaluation page: of its newest version that is not recalled, or
        of `version`. Its publisher's signed evaluations, each checked again as it is read,
        by dataset; every figure k of n with its exact interval, worked out here from the
        counts; the configurations of a dataset compared, with what decides which is first
        and whether the difference could be chance; what is not shown, and why (a record that
        no longer verifies, a key revoked since); the badge's words; and where the Hub shows
        it. An agent with no evaluation says so (`state`)."""
        if version is not None and not _VERSION.match(version):
            raise HubError("version: not a version", 404)
        return evaluation_page.evaluation(
            store, namespace, name, viewer_of(request), version=version
        )

    @app.get(
        "/v1/agents/{namespace}/{name}/badge.svg",
        name="agent_badge",
        response_class=Response,
        responses={
            200: {
                "description": "The badge",
                "content": {BADGE_TYPE: {"schema": {"type": "string"}}},
            },
            404: {
                "description": "No such agent: a badge that says so",
                "content": {BADGE_TYPE: {"schema": {"type": "string"}}},
            },
        },
    )
    def agent_badge(request: Request, namespace: str, name: str) -> Response:
        """An agent's evaluation badge, for a README: an SVG image that says the state of the
        published evaluation of its newest version, in words and whole numbers only ("evaluated,
        600 synthetic cases, 0 critical automated"; "no evaluation published"; "evaluation not
        verified"; "recalled"), as `GET .../evaluation` works it out. It is what the public
        reads, whoever asks: a token changes nothing. It may be kept for five minutes and
        shown by any site's page; it sets no cookie and reads nothing of who asks. An agent
        that does not exist is a `404` with a badge that says so."""
        (words, tone), status = evaluation_badge.message(evaluation_badge.NOT_FOUND), 404
        if _NAME.match(namespace) and _NAME.match(name):  # never looked up otherwise
            try:
                found = evaluation_page.evaluation(store, namespace, name, PUBLIC)
            except HubError as error:
                if error.status != 404:
                    raise
            else:
                words, tone, status = found["badge"]["message"], found["badge"]["tone"], 200
        image = evaluation_badge.svg(words, tone).encode("ascii", "xmlcharrefreplace")
        request.state.badge = True  # an image was made: the badge's headers (the middleware)
        return Response(image, status, media_type=BADGE_TYPE)

    @app.get("/v1/agents/{namespace}/{name}/{version}", name="agent_version")
    def agent_version(request: Request, namespace: str, name: str, version: str) -> dict[str, Any]:
        viewer = viewer_of(request)
        return served(store.version(namespace, name, version, viewer), viewer)

    def served(version: dict[str, Any], viewer: Viewer) -> dict[str, Any]:
        """A version with what the registry knows of its namespace now: the publisher type its
        administrators set after checking who publishes there (a checked fact, unlike the type
        the agent claims). Figures are worked out on read (mendari.evals.figures), never stored."""
        publisher_type = store.namespace(version["namespace"], viewer)["publisher_type"]
        return {
            **version,
            "publisher_type": publisher_type,
            "checked": {**version["checked"], "publisher_type": publisher_type},
            "figures": figures.registry(version),
        }

    @app.get("/v1/agents/{namespace}/{name}/{version}/archive", name="agent_archive")
    def agent_archive(request: Request, namespace: str, name: str, version: str) -> Response:
        viewer = viewer_of(request)
        found = store.version(namespace, name, version, viewer)
        if found["deleted"] is not None:
            raise HubError(
                f"{namespace}/{name}@{version} was deleted: {found['deleted']['reason']}", 410
            )
        return Response(
            store.archive(found["archive_sha256"], viewer),
            media_type="application/octet-stream",
            # Publisher bytes: saved, never shown, wherever the registry is served (LP-19d).
            headers={
                "x-archive-sha256": found["archive_sha256"],
                "content-disposition": "attachment",
            },
        )

    @app.post("/v1/agents/{namespace}/{name}/{version}/reports", status_code=201)
    async def add_report(
        request: Request, namespace: str, name: str, version: str
    ) -> dict[str, Any]:
        """A site shares one evaluation (LP-22f): a `mendari.site-submission/1` it signed,
        sent with its ticket's one-time secret as the bearer credential, which is checked
        before a byte of the body is read; then at most `MAX_REPORT_BYTES`, and every check of
        `hub/site_reports.py`. A publisher token no longer shares a report. Nothing refused is
        echoed. Chained `report.shared` and `site.ticket_reported`."""
        secret = bearer(request)
        ticket = await run_in_threadpool(store.ticket_for_secret, secret)
        if ticket is None:
            if secret and publisher_namespace(secret) is not None:
                raise HTTPException(
                    401,
                    "a publisher token no longer shares a report: a site signs what it shares "
                    "(`mendari site init`, then `mendari eval --share`)",
                )
            raise HTTPException(
                401,
                "a site report is sent with its ticket's secret (`mendari eval --share`, "
                "`mendari site submit`)",
            )
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_REPORT_BYTES:
                raise HTTPException(413, "the report is too large")
        # Parsed first, then checked: JSON-mode validation of a long list costs far more memory
        # than its bytes (a 1.8 MB body near 900 MB).
        try:
            parsed = from_json(bytes(body), allow_inf_nan=False)
        except ValueError:
            problem = {"type": "json_invalid", "loc": ("body",), "msg": "the body is not JSON"}
            raise RequestValidationError([problem]) from None
        if not isinstance(parsed, dict):
            raise HubError(f"the body is a {site_signing.SUBMISSION} record")
        return await run_in_threadpool(
            lambda: store.accept_submission(
                namespace,
                name,
                version,
                parsed,
                ticket_id=str(ticket["id"]),
                by=f"site:{ticket['site']}",
            )
        )

    @app.post("/v1/agents/{namespace}/{name}/{version}/evaluations", status_code=201)
    async def publish_evaluation(
        request: Request, namespace: str, name: str, version: str
    ) -> dict[str, Any]:
        """A publisher publishes an evaluation of a listed version (ADR-0020): a
        `mendari.publisher-evaluation/1` record signed with one of the namespace's keys, sent
        with its publisher token, read up to `evaluations.MAX_BYTES` once the token is checked.
        Every check of `hub/evaluations.py`, a local configuration re-run off the event loop.
        Nothing refused is echoed. Chained `evaluation.published` and `evaluation.superseded`."""
        await run_in_threadpool(require_publisher, request, namespace)
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > publisher_evaluations.MAX_BYTES:
                raise HTTPException(413, "the evaluation is too large")
        try:
            parsed = from_json(bytes(body), allow_inf_nan=False)
        except ValueError:
            problem = {"type": "json_invalid", "loc": ("body",), "msg": "the body is not JSON"}
            raise RequestValidationError([problem]) from None
        return await run_in_threadpool(
            lambda: store.publish_evaluation(
                namespace, name, version, parsed, by=actor(request), token=bearer(request)
            )
        )

    @app.get("/v1/agents/{namespace}/{name}/{version}/evaluations")
    def evaluations(request: Request, namespace: str, name: str, version: str) -> dict[str, Any]:
        """A version's live publisher evaluations (`mendari.publisher-evaluations/1`), each
        with the figures the registry works out from its counts, whether it re-ran it, and
        the publisher's own latency, cost and models, labelled. Never a ranking."""
        store.version(namespace, name, version, viewer_of(request))  # 404 as the version
        return store.evaluations(namespace, name, version)

    @app.get(
        "/v1/agents/{namespace}/{name}/{version}/evaluations/{evaluation_id}",
        name="agent_evaluation_record",
    )
    def evaluation_record(
        request: Request, namespace: str, name: str, version: str, evaluation_id: str
    ) -> dict[str, Any]:
        """One publisher evaluation as the registry stores it, live or superseded: the signed
        record itself (`record`), to check against the namespace's key (`GET
        /v1/namespaces/{namespace}`), with whether it verifies here now (`signature`) and
        whether its key was revoked since. Its id is the SHA-256 of the record's canonical
        JSON."""
        store.version(namespace, name, version, viewer_of(request))  # 404 as the version
        return store.evaluation_record(namespace, name, version, evaluation_id)

    async def site_record_body(request: Request, format: str) -> dict[str, Any]:
        """A site's signed record, read up to `site_store.MAX_TICKET_BYTES`, then its key and
        signature checked before the per-key rate is counted (LP-22e)."""
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > site_store.MAX_TICKET_BYTES:
                raise HTTPException(413, "the record is too large")
        try:
            parsed = SignedRecordRequest.model_validate(from_json(bytes(body), allow_inf_nan=False))
        except ValueError:
            problem = {"type": "json_invalid", "loc": ("body",), "msg": "not a signed record"}
            raise RequestValidationError([problem]) from None
        key_id = await run_in_threadpool(store.site_signer, parsed.record, format)
        if limiter.on:
            refused = await run_in_threadpool(
                lambda: limiter.hit("registry_ticket_key", f"site-key:{key_id}")
            )
            if refused is not None:
                raise HTTPException(
                    429,
                    f"too many requests ({refused.limit})",
                    {"Retry-After": str(refused.retry_after)},
                )
        return parsed.record

    @app.post("/v1/tickets", status_code=201, openapi_extra=_body_of(SignedRecordRequest))
    async def request_ticket(request: Request) -> dict[str, Any]:
        """A verified site asks for a ticket before it evaluates (LP-22e): a
        `mendari.site-ticket-request/1` it signed (`hub/site_signing.py`). The answer holds the
        ticket and its one-time submission secret, shown once. Chained `site.ticket_issued`."""
        record = await site_record_body(request, site_signing.TICKET_REQUEST)
        return await run_in_threadpool(store.request_ticket, record)

    @app.post("/v1/tickets/{ticket_id}/withdraw", openapi_extra=_body_of(SignedRecordRequest))
    async def withdraw_ticket(request: Request, ticket_id: str) -> dict[str, Any]:
        """A site gives up one of its open tickets (a signed
        `mendari.site-ticket-withdrawal/1`). It stays listed, withdrawn. Chained
        `site.ticket_withdrawn`."""
        record = await site_record_body(request, site_signing.TICKET_WITHDRAWAL)
        return await run_in_threadpool(store.withdraw_ticket, ticket_id, record)

    @app.get("/v1/sites/{site_id}")
    def site(site_id: str) -> dict[str, Any]:
        """A verified site (LP-22d): its name, status and key ids with their dates. A pending,
        refused or closed site answers as one that does not exist."""
        return store.public_site(site_id)

    @app.get("/v1/search")
    def search(
        request: Request,
        q: str = "",
        risk: int | None = None,
        standard: str = "",
        publisher_type: str = "",
    ) -> list[dict[str, Any]]:
        words = q.lower().split()
        found = []
        for item in store.latest(viewer_of(request)):
            text = " ".join(
                [item["id"], item["agent_name"], item["summary"], *item["questions"]]
            ).lower()
            if words and not all(word in text for word in words):
                continue
            if risk is not None and (item.get("risk") or {}).get("level") != risk:
                continue
            if standard and not any(standard.lower() in s.lower() for s in item["standards"]):
                continue
            if publisher_type and item["publisher_type"] != publisher_type:
                continue
            kept = {k: v for k, v in item.items() if k != "card_markdown"}
            found.append(
                {
                    **kept,
                    "checked": {**item["checked"], "publisher_type": item["publisher_type"]},
                    "figures": figures.registry(item, with_leaderboard=False),
                }
            )
        return sorted(found, key=lambda item: item["id"])

    return app
