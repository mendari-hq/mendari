# SPDX-License-Identifier: Apache-2.0
"""A decision's record in one statement (ADR-0033): what is made of it before the chain's lock
(`Prepared`), the read the lock carries (`opening_read`), and the rows its one statement writes
(`inserts`), every chained row in one list, in chain order.

Postgres runs the sibling statements of a data-modifying `WITH` in no order it promises, and
`verify` follows `seq`: so the chained rows are never split between two inserts, and the
`audit_events` insert is the last, the statement's main one (`Session.commit_with`)."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from mendari.core.audit._schema import _APPEND_BATCH, HASH_EPOCH, PROTECTED, RETIRED
from mendari.core.audit._usage import USAGE_COLUMNS, USAGE_UPSERT
from mendari.core.db import Insert, Write, head_read

# The columns of each table a decision's record writes, in the order its rows give them.
DECISION_COLUMNS = (
    "id",
    "created_at",
    "agent_id",
    "agent_version",
    "outcome",
    "recommendation",
    "priority",
    "confidence",
    "latency_ms",
    "cost_usd",
    "record",
    "review_status",
    "org",
    "refused",
    "provider_errors",
    "workflow_run_id",
    "after_ids",
    "agent_digest",
    "held_from",
)
NOTE_COLUMNS = ("id", "decision_id", "event", "org", "created_at", "sealed")
INPUT_COLUMNS = ("decision_id", "created_at", "ciphertext", "details")
SETTING_COLUMNS = ("name", "value")
EVENT_COLUMNS = ("decision_id", "event", "payload", "created_at", "prev_hash", "hash", "writer")

# What the opening read names inline, by kind (`literal`), never a request's text: a `settings`
# name (a mark's prefix and a key id, `phi.key_id`, hex); an organization's id (as
# `core/accounts.py`'s `ORG_ID`; any other the tenancy names goes as hex, `org_literal`); an
# agent's id (as the manifest's rule, `core/spec.py`); and an agent's digest.
LiteralKind = Literal["setting", "org", "agent", "digest"]
_TYPED: dict[str, re.Pattern[str]] = {
    "setting": re.compile(r"[a-z_.]+:?[0-9a-f]*"),
    "org": re.compile(r"[a-z0-9][a-z0-9-]{1,62}"),
    "agent": re.compile(r"[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9-]*"),
    "digest": re.compile(r"sha256:[0-9a-f]{64}"),
}


@dataclass(frozen=True)
class Prepared:
    """A decision's record, made before the chain's lock (`_Decisions._prepared`): everything
    that does not depend on the chain's head. Its id and its record's digest (the
    `record_sha256` its `decision.created` chains); its `decisions` row (`DECISION_COLUMNS`);
    its events, `(kind, body)` in the order they are chained, each body its payload made
    canonical (`_canonical`) and bound to its organization; its notes' rows (`NOTE_COLUMNS`),
    sealed where they are; its sealed input's row (`INPUT_COLUMNS`), if it keeps one; its
    usage ledger rows, each but its day (`_usage.usage_rows`); and which of the store's facts
    its write depends on: `plaintext`, an input kept in the clear under PHI mode `off` (the
    database's protection refuses it), and `sealing`, a value sealed under `encrypt` (the key's
    retirement refuses it)."""

    id: str
    digest: str
    decision: tuple[Any, ...]
    events: tuple[tuple[str, str], ...]
    notes: tuple[tuple[Any, ...], ...]
    sealed: tuple[Any, ...] | None
    usage: tuple[tuple[Any, ...], ...]
    plaintext: bool
    sealing: bool


@dataclass(frozen=True)
class Written:
    """What a record's write sent (`_Decisions._write`): its inserts, in order, the chained rows
    the last (the writer pin reads them, `tests/support/writer_pin.py`), and the input hash key
    whose epoch the write found marked or marked (None: none looked for), for the store to
    remember once committed."""

    inserts: tuple[Write, ...]
    epoch: str | None
    created: str | None = None  # the hash its decision's `decision.created` was chained with


@dataclass
class RecordAttempt:
    """May the caller still write this decision's usage separately?

    Only before the write is submitted, or after a definite refusal. A lost COMMIT reply
    need not mean rollback. Even a fenced claimant's write commits its usage (ADR-0037).
    This is an in-memory handoff, never part of a record or its commitment.
    """

    pending: bool = True
    confirmed: str | None = None  # the committed decision.created hash, when known


@dataclass(frozen=True)
class Answering:
    """What a decision's answer is committed to (ADR-0039, point 5; docs/spec/log.md section
    9.3): the salt drawn once for the decision, or given by its caller, used for every try and
    every rebuild of its record and kept nowhere; and whether the answer carries the texts held
    for a person (`outputs`, the `/decide` route's), else the view's outputs are `{}`."""

    salt: bytes
    outputs: bool = False


@dataclass(frozen=True)
class Stops:
    """What a decision's write reads of its stops under the chain's lock (ADR-0037, section 1),
    each only where it can change what is written: for the decision's organization, agent and
    digest, the first hold in force that covers it (`hold`: where the write automates), whether
    its registry approval is in force (`registry`: an agent from a registry that was vouched
    for, where the write releases an action, automates, or blocks by the agent's own rule), and
    the risk approval in force that expires last (`approval`: where the write automates under a
    stored approval, `approval_id`)."""

    org: str
    agent_id: str
    agent_digest: str
    hold: bool = False
    registry: bool = False
    approval: bool = False
    approval_id: str | None = None

    @property
    def read(self) -> bool:
        return self.hold or self.registry or self.approval


class StopsMoved(Exception):
    """A decision's write found, under the chain's lock, a stop it was not decided under
    (ADR-0037, section 1): nothing was written. `hold`: the id of a hold now in force;
    `unvouched`: its registry approval no longer in force; `approval_moved`: its risk approval
    no longer the one in force, then `approval_id` the one that is (None: none). The decision
    is rebuilt under what moved and recorded again (`Decision._record`)."""

    def __init__(
        self,
        *,
        hold: str | None = None,
        unvouched: bool = False,
        approval_moved: bool = False,
        approval_id: str | None = None,
    ) -> None:
        super().__init__("a stop moved while the decision was made")
        self.hold = hold
        self.unvouched = unvouched
        self.approval_moved = approval_moved
        self.approval_id = approval_id


def literal(value: str, kind: LiteralKind = "setting") -> str:
    """A typed id as an SQL literal, for the opening read, which carries no parameters (it
    travels in `BEGIN`'s message): a `settings` name (a mark's prefix and a key id), an
    organization's id, an agent's id or an agent's digest, each held to its own form. Anything
    else is a `ValueError`, so no request's text reaches the statement."""
    pattern = _TYPED.get(kind)
    if pattern is None:
        raise ValueError(f"the opening read names no {kind!r}")
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError("the opening read names a typed id of the store's own, never other text")
    return f"'{value}'"


def org_literal(org: str, kind: str) -> str:
    """An organization's id as an SQL expression for the opening read, on a database of `kind`:
    an id in `ORG_ID`'s form as a quoted literal (`literal`); any other the tenancy can name
    (an OIDC organization claim, a SMART registration's organization: any non-empty text) as
    its UTF-8 bytes in hex, decoded by the database (`decode`/`convert_from`, `CAST(X'..' AS
    TEXT)`), so no character of it is ever read as SQL. An empty id, or one that is not text,
    is a `ValueError`."""
    if isinstance(org, str) and _TYPED["org"].fullmatch(org):
        return literal(org, "org")
    if not isinstance(org, str) or not org:
        raise ValueError("the opening read names a typed id of the store's own, never other text")
    encoded = org.encode("utf-8").hex()
    if kind == "postgres":
        return f"convert_from(decode('{encoded}', 'hex'), 'UTF8')"
    return f"CAST(X'{encoded}' AS TEXT)"


def stop_reads(stops: Stops, kind: str) -> list[str]:
    """The opening read's subqueries of `stops`, each only where it is asked for: the first
    hold in force that covers the decision (`stop_hold`, its id), whether its registry approval
    is in force (`stop_registry`), and the risk approval in force that expires last, by its id
    and its expiry (`stop_approval`, `stop_approval_expires`), compared then with the time the
    write chains (`_decisions._stops_moved`). `kind` is the database's (`org_literal`)."""
    org, agent = org_literal(stops.org, kind), literal(stops.agent_id, "agent")
    digest = literal(stops.agent_digest, "digest")
    reads = []
    if stops.hold:
        reads.append(
            "(SELECT id FROM automation_holds WHERE lifted_at IS NULL "
            f"AND (org IS NULL OR org = {org}) AND (agent_id IS NULL OR agent_id = {agent}) "
            f"AND (agent_digest IS NULL OR agent_digest = {digest}) "
            "ORDER BY set_at, id LIMIT 1) AS stop_hold"
        )
    if stops.registry:
        reads.append(
            "EXISTS (SELECT 1 FROM registry_approvals WHERE org = "
            f"{org} AND agent_id = {agent} AND agent_digest = {digest} "
            "AND revoked_at IS NULL) AS stop_registry"
        )
    if stops.approval:
        approval = (
            f"FROM governance_approvals WHERE org = {org} AND agent_id = {agent} "
            f"AND agent_digest = {digest} AND revoked_at IS NULL "
            "ORDER BY expires_at DESC, id LIMIT 1"
        )
        reads.append(f"(SELECT id {approval}) AS stop_approval")
        reads.append(f"(SELECT expires_at {approval}) AS stop_approval_expires")
    return reads


def opening_read(
    kind: str,
    *,
    protected: bool,
    retired: str | None,
    epoch: str | None,
    stops: Stops | None = None,
) -> str:
    """The read the record's lock carries (`Backend.session`'s `reads`, ADR-0033): the chain's
    head and the database's time (`head_read`), and each fact the write depends on, only where
    today's record reads it: the database's protection (`protected`: its mark's value, as
    `protected`), the retirement of the key whose id is `retired` (`retired`), the epoch of the
    input hash key whose id is `epoch` (`epoch_marked`), and the decision's stops, each where it
    can change what is written (`stops`, ADR-0037: `stop_reads`)."""
    columns, source = head_read(kind, "audit_events")
    facts = [columns]
    if protected:
        facts.append(f"(SELECT value FROM settings WHERE name = {literal(PROTECTED)}) AS protected")
    if retired is not None:
        facts.append(
            f"EXISTS (SELECT 1 FROM settings WHERE name = {literal(RETIRED + retired)}) AS retired"
        )
    if epoch is not None:
        facts.append(
            f"EXISTS (SELECT 1 FROM settings WHERE name = {literal(HASH_EPOCH + epoch)}) "
            "AS epoch_marked"
        )
    if stops is not None:
        facts.extend(stop_reads(stops, kind))
    return f"SELECT {', '.join(facts)} {source}"


def inserts(
    prepared: Sequence[Prepared],
    chained: Sequence[tuple[str, str, str, str, str, str]],
    *,
    day: str,
    settings: Sequence[tuple[str, str]],
    writer: int,
) -> tuple[Insert, ...]:
    """The rows a write of `prepared` inserts, by table: `settings` (the epoch's mark, a plain
    insert: under the lock nothing else writes it, so a conflict is an error that rolls the
    record back), the decisions, their notes, their sealed inputs, their usage on `day` (summed
    by its key and in its key's order, so no ledger row is changed twice in one statement and
    their rows are locked in one order), and last every chained row (`chained`, as `_linked`
    gives them) in one list, in chain order, each naming `writer`."""
    if not chained or len(chained) > _APPEND_BATCH:
        raise ValueError(f"a record chains 1 to {_APPEND_BATCH} events in one statement")
    written: list[Insert] = []
    if settings:
        written.append(Insert("settings", SETTING_COLUMNS, tuple(settings)))
    written.append(Insert("decisions", DECISION_COLUMNS, tuple(p.decision for p in prepared)))
    notes = tuple(row for p in prepared for row in p.notes)
    if notes:
        written.append(Insert("notes", NOTE_COLUMNS, notes))
    sealed = tuple(p.sealed for p in prepared if p.sealed is not None)
    if sealed:
        written.append(Insert("decision_inputs", INPUT_COLUMNS, sealed))
    usage = _summed(row for p in prepared for row in p.usage)
    if usage:
        rows = tuple((day, *row) for row in usage)
        written.append(Insert("usage_ledger", USAGE_COLUMNS, rows, then=USAGE_UPSERT))
    written.append(Insert("audit_events", EVENT_COLUMNS, tuple((*row, writer) for row in chained)))
    return tuple(written)


def _summed(rows: Iterable[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    """Usage ledger rows (each but its day: organization, provider type, purpose, then its
    counts and cost) summed by their key, in the key's order."""
    by_key: dict[tuple[Any, ...], list[Any]] = {}
    for org, provider_type, purpose, *counts in rows:
        kept = by_key.setdefault((org, provider_type, purpose), [0] * len(counts))
        for n, count in enumerate(counts):
            kept[n] += count
    return [(*key, *by_key[key]) for key in sorted(by_key)]
