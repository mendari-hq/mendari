# SPDX-License-Identifier: Apache-2.0
"""Idempotency keys (ADR-0037, section 2): a request sent again with the key it was sent with is
answered as the first was, and does its work once.

What is stored is never the key: `key_hash`, an HMAC-SHA-256 of the caller's scope and key
under a key derived from the deployment's input hash key (HKDF-SHA-256, info
`mendari-idempotency/1`), or, with no hash key (PHI mode `off`), a SHA-256 under that label.
Rotating the input hash key forgets every key reserved before it (a resend is then a new
request): the process keeps no previous hash key.

**The tables** (`idempotency_keys` in the engine's store, `hub_idempotency` in the registry's;
one shape): a row a key, by its scope (the organization and the principal's opaque id) and its
hash, with the request's fingerprint, its route, its `state` (`reserved`, `released`, `partial`,
`committed`), a `generation` each takeover raises and a random `claim`, a lease in the
database's time, stable effect ids plus work or result references as each becomes known,
the number of parts, what the ids name, the answer's status and its times. A request with
several effects has one row a part (`idempotency_parts`, `hub_idempotency_parts`). No answer is
stored: a replay is rebuilt from what the request recorded (`server/idempotency.py`).

**The statements**, each alone in its transaction, on the counters' pool (ADR-0036: a single
autocommit row, outside the chain's lock), each inside `repeatable()` (a request sent again
makes it again harmlessly, so it is no part of what the request `kept`):

- `reserve`: `INSERT ... ON CONFLICT DO UPDATE ... WHERE` the row there is past its day
  `RETURNING`: a key past its lifetime is a new request (ADR-0037, section 2, point 6), its
  row taken over in the same statement, its generation raised. A row returned is ours. An empty
  answer is never "no row" (on Postgres under READ COMMITTED an insert that waited on another's
  insert of the key gets nothing, and its snapshot does not see that row): a fresh read follows,
  a new statement, within `READ_BACK_S`.
- `bind_decision`: append only two digests to the reserved id and set a versioned kind
  with two bounded finding counts for a FHIR decision. The id never changes. The update
  requires the live reservation's original random ownership token and generation.
- `bind_evaluation`: bind the reserved run to its resolved inputs before the first case.
  Its guarded save adds the report commitment and its audit event's predecessor.
- `take_over`: one `UPDATE` raising the generation of a row whose lease has passed, or that was
  given back (`released`) or left part way (`partial`).
- `release`: a row whose request committed nothing chained is given back (`released`) with its
  ids kept, so a resend asks the agent's service with the same upstream keys; `forget` deletes
  it where nothing upstream was asked.

**The fence.** The chained write that carries the effect advances the reservation in the
same statement (`guard`) while the owner and generation still hold it `reserved`. Only
the last effect commits the parent. Every chained row is conditioned on it (`GUARD`): a
claimant taken over writes nothing chained (`Session.fenced`). A route whose only work is its
one chained write reserves inside that write instead (`reservation`, the write's guard), as
`committed`, by the same one statement, which takes over a row past its day as `reserve` does.

**The purge** (`purge`, the retention job's) runs on the unchained pool (ADR-0038, point 5),
never the counters'. A fixed batch of parents is cleared in bounded pages of parts,
then the still-expired parents with no children are removed.

The CDS hook binds each decision's inputs before the provider, still on counters. Its
record advances the parent and that exact part in the one held statement. Outside the
lock each write of either table travels with its COMMIT (invariant W, `test_lock_tables`).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from mendari.core import clock
from mendari.core.db import (
    GUARD,
    MAX_WRITE_PARAMETERS,
    READ_BACK_S,
    Backend,
    Delete,
    Insert,
    Read,
    Update,
    Write,
    repeatable,
)
from mendari.core.db import Session as _Session
from mendari.errors import ChainWriteDiverged, MendariError, PartlyDone, StoreBusy, Unavailable

if TYPE_CHECKING:
    from mendari.core.decision import Decision
    from mendari.providers.agent import Connection

State = Literal["reserved", "released", "partial", "committed"]
STATES: tuple[State, ...] = ("reserved", "released", "partial", "committed")
# The label of the key derived for keys and fingerprints (HKDF's info).
INFO = b"mendari-idempotency/1"
# How long a key lives from its reservation (ADR-0037, section 2, point 6), unless the
# deployment's input retention is shorter.
KEY_TTL_S = 24 * 3600
EVALUATION_BOUND = "evaluation/1"
# The most a `409`'s `Retry-After` says while another request holds the key.
MOST_RETRY_AFTER_S = 30
# Expired rows the retention job deletes in one statement (and their parts in one more).
PURGE_BATCH = 1000
# A key, as the header carries it: 1 to 255 printable ASCII characters.
MOST_KEY_CHARS = 255
# Joining an organization is a person's operation even before they have an
# organization. This string is outside the organization grammar. Only key
# rows use it, never business data or the current tenancy.
PERSON_SCOPE = "@person"
# What the ids of a row are, as `result_kind` names them.
ResultKind = Literal[
    "decision", "decisions", "hold", "lift", "action", "start", "receipt", "record", "evaluation"
]

# The database's time, in milliseconds since the epoch, on each database: a lease is the
# database's, so instances whose clocks differ agree on it.
_NOW_MS = {
    "postgres": "(extract(epoch FROM clock_timestamp()) * 1000)::bigint",
    "sqlite": "CAST((julianday('now') - 2440587.5) * 86400000 AS INTEGER)",
}

# What an insert of a key does where the key's row is there already: the row is taken over
# only where it is past its day (a key past its lifetime is a new request, ADR-0037, section 2,
# point 6), its generation raised so that no claimant of the old row writes under the new; a
# row within its day is left as it is, and the insert returns nothing.
_TAKEN_IF_EXPIRED = (
    "ON CONFLICT (org, principal, key_hash) DO UPDATE SET fingerprint = excluded.fingerprint, "
    "route = excluded.route, state = excluded.state, generation = {keys}.generation + 1, "
    "claim = excluded.claim, lease_until = excluded.lease_until, ids = excluded.ids, "
    "parts = excluded.parts, result_kind = excluded.result_kind, status = excluded.status, "
    "created_at = excluded.created_at, expires_at = excluded.expires_at "
    "WHERE {keys}.expires_at <= {now}"
)


def taken_if_expired(keys: str, now: str) -> str:
    """The `ON CONFLICT` clause of a key's insert (`_TAKEN_IF_EXPIRED`), for the table `keys`
    and the database's time `now`."""
    return _TAKEN_IF_EXPIRED.format(keys=keys, now=now)


# A key row's columns, in the order a reservation inserts them.
KEY_COLUMNS = (
    "org",
    "principal",
    "key_hash",
    "fingerprint",
    "route",
    "state",
    "generation",
    "claim",
    "lease_until",
    "ids",
    "parts",
    "result_kind",
    "status",
    "created_at",
    "expires_at",
)
# Each store's two tables (`IdempotencyKeys`).
ENGINE_TABLES = ("idempotency_keys", "idempotency_parts")
REGISTRY_TABLES = ("hub_idempotency", "hub_idempotency_parts")


def schema(keys: str, parts: str) -> str:
    """The two tables' DDL, by their names: the engine's and the registry's are one shape."""
    return f"""
CREATE TABLE IF NOT EXISTS {keys} (
    org          TEXT NOT NULL,
    principal    TEXT NOT NULL,
    key_hash     TEXT NOT NULL,
    fingerprint  TEXT NOT NULL,
    route        TEXT NOT NULL,
    state        TEXT NOT NULL,
    generation   INTEGER NOT NULL,
    claim        TEXT NOT NULL,
    lease_until  BIGINT NOT NULL,
    ids          TEXT NOT NULL,
    parts        INTEGER NOT NULL,
    result_kind  TEXT NOT NULL,
    status       INTEGER,
    created_at   BIGINT NOT NULL,
    expires_at   BIGINT NOT NULL,
    PRIMARY KEY (org, principal, key_hash)
);
CREATE INDEX IF NOT EXISTS {keys}_expiry ON {keys} (expires_at);
CREATE TABLE IF NOT EXISTS {parts} (
    org          TEXT NOT NULL,
    principal    TEXT NOT NULL,
    key_hash     TEXT NOT NULL,
    part         INTEGER NOT NULL,
    id           TEXT NOT NULL,
    state        TEXT NOT NULL,
    PRIMARY KEY (org, principal, key_hash, part)
)"""


Why = Literal["not_kept", "sealed", "erased", "reviewed", "shown_once", "not_replayed"]
# Why a replay leaves a field out (ADR-0037, section 2, point 7), each a code.
NOT_REPLAYED: tuple[Why, ...] = (
    "not_kept",
    "sealed",
    "erased",
    "reviewed",
    "shown_once",
    "not_replayed",
)


@dataclass(frozen=True)
class Created:
    """A replayed decision's committed `decision.created` (ADR-0039, point 5): its hash, which the
    replay's pending receipt names, and whether the log holds a leaf for it yet (only then can a
    head cover it, and the full receipt is looked for)."""

    event_hash: str
    logged: bool


@dataclass
class Replay:
    """A replay's answer: its body, and what it leaves out, by field. `gone`: the request's
    content was erased, and its answer is not rebuilt (`410`). `created`: a decision's, read with
    its events, for its receipt."""

    body: dict[str, Any]
    unavailable: dict[str, Why] = field(default_factory=dict)
    gone: bool = False
    created: Created | None = None

    def replayed(self) -> dict[str, Any]:
        """The body with its `replay` object, which every keyed route's schema declares."""
        return {
            **self.body,
            "replay": {"complete": not self.unavailable, "unavailable": dict(self.unavailable)},
        }


class KeyRefused(MendariError):
    """An `Idempotency-Key` header that is not one (ADR-0037, section 2, point 1): a `400` that
    repeats nothing it was sent."""


class KeyRaced(MendariError):
    """A key reserved inside a route's one chained write met another request's row for it: the
    write is rolled back, and the request is answered from that row (`server/idempotency.py`)."""


class ClaimFenced(MendariError):
    """A claimant whose key was taken over wrote nothing chained (its guard was short): the
    request is answered from the row as it stands now."""


def parse_key(value: str) -> str:
    """The key an `Idempotency-Key` header carries: a Structured Field string (quoted, `\\"`
    and `\\\\` escaped) or, for older clients, a bare token; 1 to 255 printable ASCII
    characters. Anything else is `KeyRefused`, whose message repeats none of it."""
    text = value.strip(" \t")
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        inner, found, escaped = text[1:-1], [], False
        for char in inner:
            if escaped:
                if char not in '"\\':
                    raise KeyRefused(_REFUSED_KEY)
                found.append(char)
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                raise KeyRefused(_REFUSED_KEY)
            else:
                found.append(char)
        if escaped:
            raise KeyRefused(_REFUSED_KEY)
        text = "".join(found)
    elif '"' in text:
        raise KeyRefused(_REFUSED_KEY)
    if not 1 <= len(text) <= MOST_KEY_CHARS or not all(" " <= c <= "~" for c in text):
        raise KeyRefused(_REFUSED_KEY)
    return text


_REFUSED_KEY = (
    "an Idempotency-Key is a quoted string (or a bare token) of 1 to 255 printable ASCII characters"
)


def derived_key(hash_key: bytes) -> bytes:
    """The key under which keys and fingerprints are hashed: HKDF-SHA-256 of the input hash
    key, info `mendari-idempotency/1`. Empty without a hash key (PHI mode `off`)."""
    if not hash_key:
        return b""
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=INFO).derive(hash_key)


def _framed(*fields: str | bytes) -> bytes:
    """Each field length-prefixed (8 bytes, big-endian), so no two lists frame alike."""
    out = bytearray()
    for part in fields:
        raw = part.encode() if isinstance(part, str) else part
        out += len(raw).to_bytes(8, "big") + raw
    return bytes(out)


def _keyed(secret: bytes, label: str, *fields: str | bytes) -> str:
    message = _framed(label, *fields)
    if secret:
        return hmac.new(secret, message, hashlib.sha256).hexdigest()
    return hashlib.sha256(INFO + message).hexdigest()


def key_hash(secret: bytes, org: str, principal: str, key: str) -> str:
    """What is stored of a key (never the key): keyed by the derived key (`derived_key`), over
    the caller's organization, principal and key."""
    return _keyed(secret, "key", org, principal, key)


def canonical_body(body: bytes) -> bytes:
    """A body as its fingerprint reads it: canonical JSON (sorted keys, no spaces) where it is
    JSON, its bytes otherwise."""
    try:
        parsed = json.loads(body) if body else None
    except ValueError:
        return body
    return json.dumps(parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def fingerprint(
    secret: bytes,
    method: str,
    route: str,
    path_params: Mapping[str, Any],
    query: Sequence[tuple[str, str]],
    body: bytes,
    *,
    binary: bool = False,
    ordered_values: bool = False,
) -> str:
    """A request's fingerprint (ADR-0037, section 2, point 3): its method, its route's
    template, its path parameters, its query and its body (`canonical_body`), keyed as a key
    is. Archive bytes never go through a JSON parser. Routes that bind repeated
    values in order sort only by name, leaving existing fingerprints unchanged."""
    params = json.dumps({k: str(v) for k, v in path_params.items()}, sort_keys=True)
    listed = json.dumps(
        sorted(query, key=lambda pair: pair[0]) if ordered_values else sorted(query)
    )
    return _keyed(
        secret,
        "fingerprint",
        method.upper(),
        route,
        params,
        listed,
        body if binary else canonical_body(body),
    )


@dataclass(frozen=True)
class KeyScope:
    """Whose a key is: an organization and a principal's stable opaque id (`Principal.id`),
    never a chain name (a person's is an email)."""

    org: str
    principal: str


@dataclass(frozen=True)
class KeyRow:
    """A key's row as read (`IdempotencyKeys.look_up`), with its parts' (part: (id, state))."""

    org: str
    principal: str
    key_hash: str
    fingerprint: str
    route: str
    state: State
    generation: int
    claim: str
    lease_until: int
    ids: tuple[str, ...]
    parts: int
    result_kind: str
    status: int | None
    created_at: int
    expires_at: int
    now: int
    part_rows: Mapping[int, tuple[str, str]] = field(default_factory=dict)

    @property
    def live(self) -> bool:
        """A reservation whose lease has not passed: another request holds the key."""
        return self.state == "reserved" and self.lease_until > self.now

    @property
    def remaining_s(self) -> int:
        """Seconds until its lease passes, at least 1 and at most `MOST_RETRY_AFTER_S`."""
        left = -(-(self.lease_until - self.now) // 1000)
        return max(1, min(MOST_RETRY_AFTER_S, int(left)))

    @property
    def expired(self) -> bool:
        return self.expires_at <= self.now

    def uncommitted_parts(self) -> dict[int, str]:
        """The parts not committed yet, by number: their ids."""
        return {n: id_ for n, (id_, state) in self.part_rows.items() if state != "committed"}

    def confirmed_by(self, read: KeyRow | None) -> bool:
        """After a lost counter reply require the exact expected parent and children.

        Only the time of the fresh read may differ. A reserved row must
        still be live before the owner may begin any dependent work.
        """
        return (
            read is not None
            and not read.expired
            and (self.state != "reserved" or read.live)
            and self == replace(read, now=self.now)
        )


def _row(found: Mapping[str, Any], parts: Sequence[Mapping[str, Any]] = ()) -> KeyRow:
    return KeyRow(
        org=str(found["org"]),
        principal=str(found["principal"]),
        key_hash=str(found["key_hash"]),
        fingerprint=str(found["fingerprint"]),
        route=str(found["route"]),
        state=found["state"],
        generation=int(found["generation"]),
        claim=str(found["claim"]),
        lease_until=int(found["lease_until"]),
        ids=tuple(str(found["ids"]).split()),
        parts=int(found["parts"]),
        result_kind=str(found["result_kind"]),
        status=None if found["status"] is None else int(found["status"]),
        created_at=int(found["created_at"]),
        expires_at=int(found["expires_at"]),
        now=int(found["now"]),
        part_rows={int(p["part"]): (str(p["id"]), str(p["state"])) for p in parts},
    )


@dataclass
class Claim:
    """A request's hold on its key while it works (ADR-0037, section 2, points 4 and 5): the
    row's scope, hash and generation, the ids its effects take, and what became of it. Set for
    the request's route (`claiming`), read by the store that writes the effect (`claimed`).

    `in_write`: no row was reserved before the work; the route's one chained write reserves it
    (`IdempotencyKeys.reservation`). `parts`: the parts still to do, by number, with their ids.
    The flags say what the write found: `committed` (the row is committed with the effect),
    `fenced` (the claimant was taken over: nothing chained), `raced` (another request's row met
    the write's reservation), `upstream` (an agent's service or a model was asked)."""

    keys: IdempotencyKeys
    scope: KeyScope
    key_hash: str
    fingerprint: str
    route: str
    result_kind: str
    generation: int = 0
    ids: tuple[str, ...] = ()
    parts: dict[int, str] = field(default_factory=dict)
    in_write: bool = False
    status: int = 200
    committed: bool = False
    fenced: bool = False
    raced: bool = False
    upstream: bool = False
    answered_ids: tuple[str, ...] | None = None
    # A reserved decision can bind its resolved inputs before the first dependent call.
    # Its guard and upstream id still belong to the ordinary decision claim.
    before_decision: Callable[[Claim, Decision, Mapping[str, Any], int, int], None] | None = field(
        default=None, repr=False
    )
    before_fhir: Callable[[Mapping[str, Any], Mapping[str, Any]], None] | None = field(
        default=None, repr=False
    )
    connection_for: Callable[[str, str], Connection | None] | None = field(default=None, repr=False)
    decision_deadline: float | None = None
    evaluation_deadline: float | None = None
    evaluation_current: Callable[[], bool] | None = field(default=None, repr=False)
    evaluation_paid: bool = False
    owner: str = field(default="", repr=False)
    unconfirmed: bool = False
    committed_kind: str | None = None
    busy_hold: bool = False
    previous_hold: tuple[KeyRow, Replay | None] | None = field(default=None, repr=False)
    # The exact parent a test run or ordered operation owns. A decision in
    # an ordered operation has only its own id in ids. Keep all ordinals here.
    bound: KeyRow | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        # A writer owns one identity outside all tries, even if an earlier
        # result is found before this request needs its conditional insert.
        if self.in_write and not self.owner:
            self.owner = ids_claim()

    def check_opening(self, row: Mapping[str, Any]) -> None:
        """Settle an existing result before a mutable precondition can hide it."""
        if row.get("key_hash") is None:
            return
        previous = _row(row)
        if previous.expired:
            return
        if self.busy_hold:
            replay = None
            if row.get("hold_id") is not None:
                replay = Replay(
                    body={
                        k.removeprefix("hold_"): v for k, v in row.items() if k.startswith("hold_")
                    }
                )
            self.previous_hold = (previous, replay)
        self.raced = True
        raise KeyRaced("another request with this key was answered first")

    def owns(self) -> str:
        """Generations can restart at zero after expiry, purge or an abandoned request."""
        owner = (
            "generation = ? AND claim = ? AND fingerprint = ? AND route = ? "
            f"AND state = 'reserved' AND expires_at > {self.keys._now}"
        )
        if self.bound is not None:
            owner += (
                f" AND lease_until > {self.keys._now} AND status IS NULL "
                "AND parts = ? AND result_kind = ? AND ids = ?"
            )
        return owner

    def identity(self) -> tuple[Any, ...]:
        owner = (self.generation, self.owner, self.fingerprint, self.route)
        if self.bound is not None:
            return (*owner, self.bound.parts, self.bound.result_kind, " ".join(self.bound.ids))
        return owner

    def _witness(self, row: KeyRow) -> bool:
        """After a cut COMMIT require this effect, even for a still-reserved parent."""
        kind = self.committed_kind or self.result_kind
        ids = self.answered_ids if self.answered_ids is not None else self.ids
        count, last = 1, True
        children: dict[int, tuple[str, str]] = {}
        if self.bound is not None:
            kind, ids, count = self.bound.result_kind, self.bound.ids, self.bound.parts
            if count > 1:
                part = min(self.parts)
                children = dict(self.bound.part_rows)
                children[part] = (self.parts[part], "committed")
                last = part == count - 1
        return (
            (row.org, row.principal, row.key_hash)
            == (self.scope.org, self.scope.principal, self.key_hash)
            and row.state == ("committed" if last else "reserved")
            and row.claim == self.owner
            and row.generation == self.generation
            and row.fingerprint == self.fingerprint
            and row.route == self.route
            and row.result_kind == kind
            and row.ids == ids
            and row.status == (self.status if last else None)
            and row.parts == count
            and row.part_rows == children
        )

    def finish_reserved(self, *, fenced: bool, missing_counts: bool) -> None:
        """A committed PostgreSQL transaction may have written only its usage.

        Without the guard's count, require the same committed reservation,
        including its owner even when a recycled key has the same generation.
        An unavailable witness may not start another attempt or release a claim.
        """
        if missing_counts:
            self.unconfirmed = True
            try:
                row = self.keys.look_up(self.scope, self.key_hash)
            except Unavailable:
                raise PartlyDone("connection") from None
            if row is None:
                raise PartlyDone("connection")
            fenced = fenced or not self._witness(row)
        if fenced:
            self.fenced = True
            raise ClaimFenced("this request's key was taken over")
        self.unconfirmed = False
        self.committed = True

    def _parent(self, *, finished: bool) -> Update:
        """Even a part first takes the parent row, so it cannot race a takeover."""
        keys, _ = self.keys.tables
        scope = (self.scope.org, self.scope.principal, self.key_hash)
        columns = ("state", "status") if finished else ("state",)
        values: tuple[Any, ...] = ("committed", self.status) if finished else ("reserved",)
        return Update(
            keys,
            ("org", "principal", "key_hash"),
            columns,
            ((*scope, *values),),
            where=self.owns(),
            where_params=self.identity(),
            guard=True,
        )

    def guard(self, *, part: int | None = None, last: bool = True) -> list[Update]:
        """Commit the claim with the effect, including a part's row if there is one."""
        keys, parts = self.keys.tables
        scope = (self.scope.org, self.scope.principal, self.key_hash)
        if self.bound is not None:
            if self.bound.parts > 1:
                part = min(self.parts)
                last = part == self.bound.parts - 1
            if self.ids != (self.bound.ids[part or 0],):
                raise ClaimFenced("this decision is not the next reserved part")
        parent = self._parent(finished=part is None or last)
        if part is None:
            # Omitting an ordinal must never finish a multi-decision operation.
            where = parent.where + " AND parts = 1"
            params = parent.where_params
            if self.result_kind == "decision" and self.bound is None:
                # The lease is a commit deadline even before another client takes
                # over. FHIR and SMART extend their original id with input digests.
                # State is authoritative. A successful owner overwrites the
                # response status, which is meaningful only after commit.
                where += f" AND lease_until > {self.keys._now} AND result_kind = ? AND ids = ?"
                params = (
                    *params,
                    self.committed_kind or self.result_kind,
                    " ".join(self.answered_ids if self.answered_ids is not None else self.ids),
                )
            return [replace(parent, where=where, where_params=params)]
        # The parent UPDATE contends with takeover, including on PostgreSQL. Its
        # predicate sees the children before any changes in this statement. The
        # unique ordinal key, count and range prove a full contiguous prefix.
        joined = (
            f"p.org = {keys}.org AND p.principal = {keys}.principal "
            f"AND p.key_hash = {keys}.key_hash"
        )
        expected = self.parts.get(part, "")
        # The bound parent's vector starts with its UUIDs (36 characters
        # and one space each). Check even siblings that were not just written
        # without adding one parameter per order to the held statement.
        sibling = (
            f" OR p.id <> substr({keys}.ids, 1 + p.part * 37, 36)" if self.bound is not None else ""
        )
        progress = (
            f" AND lease_until > {self.keys._now} AND parts > 1 AND ? >= 0 "
            f"AND parts {'=' if last else '>'} ? AND ? <> '' "
            f"AND (SELECT COUNT(*) FROM {parts} p WHERE {joined}) = parts "
            f"AND NOT EXISTS (SELECT 1 FROM {parts} p WHERE {joined} AND ("
            f"p.part < 0 OR p.part >= {keys}.parts OR "
            "p.state <> CASE WHEN p.part < ? THEN 'committed' ELSE 'reserved' END "
            f"OR (p.part = ? AND p.id <> ?){sibling}))"
        )
        return [
            replace(
                parent,
                where=parent.where + progress,
                where_params=(*parent.where_params, part, part + 1, expected, part, part, expected),
            ),
            Update(
                parts,
                ("org", "principal", "key_hash", "part"),
                ("state",),
                ((*scope, part, "committed"),),
                where="state = 'reserved' AND id = ?",
                where_params=(expected,),
                when=GUARD,
            ),
        ]

    def evaluation_guard(self, before: str, commitment: str) -> Update:
        """Commit only the bound run, under the same live owner as its model work."""
        if self.committed_kind != EVALUATION_BOUND or len(self.ids) != 2:
            raise ValueError("the evaluation has no input commitment")
        self.answered_ids = (*self.ids, before, commitment)
        guard = self._parent(finished=True)
        return replace(
            guard,
            columns=(*guard.columns, "ids"),
            rows=((*guard.rows[0], " ".join(self.answered_ids)),),
            where=(
                f"{guard.where} AND lease_until > {self.keys._now} "
                "AND parts = 1 AND result_kind = ? AND ids = ? AND status IS NULL"
            ),
            where_params=(*guard.where_params, EVALUATION_BOUND, " ".join(self.ids)),
        )

    def bound_guard(self, references: tuple[str, ...], *, finished: bool) -> Update:
        """Change a single reservation only while the same owner holds this exact work.

        The first resolution, any dependent pin change and the final draft all
        compare the *previous* references. Only the last write commits the key.
        """
        guard = self._parent(finished=finished)
        # An exact parent (a version's tests) already compared the lease,
        # kind and previous references in owns(). Send those values once.
        if self.bound is None:
            guard = replace(
                guard,
                where=(
                    f"{guard.where} AND lease_until > {self.keys._now} AND parts = 1 "
                    "AND status IS NULL AND result_kind = ? AND ids = ?"
                ),
                where_params=(*guard.where_params, self.result_kind, " ".join(self.ids)),
            )
        elif (self.bound.parts, self.bound.result_kind, self.bound.ids) != (
            1,
            self.result_kind,
            self.ids,
        ):
            raise ValueError("expected a single reservation bound to this exact work")
        return replace(
            guard,
            columns=(*guard.columns, "ids"),
            rows=((*guard.rows[0], " ".join(references)),),
        )


def commit_reserved(
    claim: Claim,
    db: _Session,
    changes: Sequence[Write],
    *,
    result_ids: tuple[str, ...] | None = None,
    required: Read | None = None,
    check: Callable[[Sequence[Write]], None] | None = None,
) -> None:
    """Settle one pre-reserved operation and its whole effect under the same guard.

    A result known only at commit can replace the reservation's references. Compare
    the pinned work as well as ownership and require a live lease for that transition.
    """
    if claim.in_write or claim.parts:
        raise ValueError("expected a single reserved operation")
    if result_ids is None:
        guard = claim._parent(finished=True)
    else:
        claim.answered_ids = result_ids
        guard = claim.bound_guard(result_ids, finished=True)
    if required is not None:
        if required.lock:
            raise ValueError("a commit condition cannot request a row lock")
        guard = replace(
            guard,
            where=f"{guard.where} AND EXISTS ({required.sql})",
            where_params=(*guard.where_params, *required.params),
        )
    writes: list[Write] = [guard, *(replace(change, when=GUARD) for change in changes)]
    if check is not None:
        check(writes)
    db.commit_with(writes, "")
    claim.finish_reserved(fenced=db.fenced, missing_counts=db.counts is None)


_CLAIM: ContextVar[Claim | None] = ContextVar("mendari_idempotency_claim", default=None)


@contextmanager
def claiming(claim: Claim | None) -> Iterator[Claim | None]:
    """`claim` is the request's for the block, in this context and its copies (a route's
    thread)."""
    token = _CLAIM.set(claim)
    try:
        yield claim
    finally:
        _CLAIM.reset(token)


def claimed(result_kind: str | None = None) -> Claim | None:
    """The request's claim, if it has one (and, given `result_kind`, only one for that kind of
    result): what a store writes its effect under."""
    found = _CLAIM.get()
    if found is None or (result_kind is not None and found.result_kind != result_kind):
        return None
    return found


class IdempotencyKeys:
    """A store's key rows (`ENGINE_TABLES`, `REGISTRY_TABLES`), on its database (`_db`)."""

    def __init__(self, db: Backend, tables: tuple[str, str] = ENGINE_TABLES) -> None:
        self._db = db
        self.tables = tables

    @property
    def _now(self) -> str:
        return _NOW_MS[self._db.kind]

    def _lookup_read(self, scope: KeyScope, hashed: str) -> Read:
        keys, parts = self.tables
        # A single snapshot even on READ COMMITTED. Return the (potentially
        # long) vector of references just once, and detect stray single parts.
        columns = ", ".join(f"k.{name}" for name in KEY_COLUMNS if name != "ids")
        return Read(
            f"SELECT {columns}, CASE WHEN p.part > 0 THEN NULL ELSE k.ids END AS ids, "
            f"{self._now} AS now, p.part, p.id, p.state AS part_state FROM {keys} k "
            f"LEFT JOIN {parts} p ON p.org = k.org AND p.principal = k.principal "
            "AND p.key_hash = k.key_hash WHERE k.org = ? AND k.principal = ? "
            "AND k.key_hash = ? ORDER BY p.part",
            (scope.org, scope.principal, hashed),
        )

    @staticmethod
    def _joined(found: list[dict[str, Any]]) -> KeyRow | None:
        if not found:
            return None
        children = [
            {"part": row["part"], "id": row["id"], "state": row["part_state"]}
            for row in found
            if row["part"] is not None
        ]
        return _row(found[0], children)

    def _read(self, db: _Session, scope: KeyScope, hashed: str) -> KeyRow | None:
        read = self._lookup_read(scope, hashed)
        return self._joined(db.all(read.sql, read.params))

    def look_up(self, scope: KeyScope, hashed: str) -> KeyRow | None:
        """The key's row as it stands, on the readers' pool; an expired one is none."""
        found = self._joined(self._db.select(self._lookup_read(scope, hashed)))
        return None if found is None or found.expired else found

    def bind_decision(self, row: KeyRow, kind: str, references: tuple[str, str]) -> bool:
        """Bind one reserved decision to its work and immutable reference before providers.

        The original id stays first. Only an unbound live owner may append these two
        digests. A takeover reads them back and must match them instead of rebinding.
        As for reserve, one counter write travels with COMMIT, outside the chain lock.
        """
        if self.tables != ENGINE_TABLES or len(row.ids) != 1:
            raise ValueError("a single engine decision is required")
        bound = Update(
            "idempotency_keys",
            ("org", "principal", "key_hash"),
            ("ids", "result_kind"),
            ((row.org, row.principal, row.key_hash, " ".join((*row.ids, *references)), kind),),
            where=(
                "state = 'reserved' AND result_kind = 'decision' AND parts = 1 AND ids = ? "
                "AND generation = ? AND claim = ? AND fingerprint = ? AND route = ? "
                f"AND expires_at > {self._now} AND lease_until > {self._now}"
            ),
            where_params=(row.ids[0], row.generation, row.claim, row.fingerprint, row.route),
            guard=True,
        )
        with repeatable(), self._db.session(exclusive=False, counter=True, reads=[]) as db:
            db.commit_with([bound], "")
            return db.counts == [1]

    def bind_evaluation(self, claim: Claim, work: str) -> bool:
        """A single conditional counter write, never an overwrite on takeover."""
        if self.tables != ENGINE_TABLES or claim.result_kind != "evaluation" or len(claim.ids) != 1:
            raise ValueError("expected one reserved evaluation")
        named = (claim.scope.org, claim.scope.principal, claim.key_hash)
        keys, _ = self.tables
        with repeatable(), self._db.session(exclusive=False, counter=True, reads=[]) as db:
            bound = Update(
                keys,
                ("org", "principal", "key_hash"),
                ("ids", "result_kind"),
                ((*named, " ".join((*claim.ids, work)), EVALUATION_BOUND),),
                where=(
                    f"{claim.owns()} AND lease_until > {self._now} AND parts = 1 "
                    "AND result_kind = 'evaluation' AND ids = ? AND status IS NULL"
                ),
                where_params=(*claim.identity(), claim.ids[0]),
                guard=True,
            )
            db.commit_with([bound], "")
            return db.counts == [1]

    def bind_part(self, claim: Claim, references: tuple[str, ...], *, lease_s: float) -> KeyRow:
        """Append a part's commitments once, before its first upstream call.

        The current reference vector and progress are compared under the same
        parent guard as the record. An already bound part can only renew its
        lease. Each decision gets its own deadline within the original lifetime.
        """
        row = claim.bound
        if row is None or self.tables != ENGINE_TABLES or row.parts < 1:
            raise ValueError("expected a reserved engine decision")
        parent = claim.guard()[0]
        with (
            repeatable(),
            self._db.session(
                exclusive=False, counter=True, reads=[Read(f"SELECT {self._now} AS now")]
            ) as db,
        ):
            now = int(db.found[0][0]["now"])
            lease = min(row.expires_at, now + int(lease_s * 1000))
            ids = (*row.ids, *references)
            updated = replace(
                parent,
                columns=("ids", "lease_until"),
                rows=((row.org, row.principal, row.key_hash, " ".join(ids), lease),),
            )
            db.commit_with([updated], "")
            counts = db.counts
        expected = replace(row, ids=ids, lease_until=lease, now=now)
        if counts == [1] or (
            counts is None and expected.confirmed_by(self.look_up(claim.scope, claim.key_hash))
        ):
            return expected
        claim.fenced = True
        raise ClaimFenced("the reservation changed before the decision")

    def reserve(
        self,
        scope: KeyScope,
        hashed: str,
        *,
        fingerprint: str,
        route: str,
        result_kind: str,
        ids: Sequence[str],
        lease_s: float,
        ttl_s: float = KEY_TTL_S,
        part_ids: Sequence[str] | None = None,
    ) -> tuple[KeyRow, bool]:
        """Reserve the key before any work: the row as it stands, and whether this request
        inserted it (it is then the claimant: at generation 0, or, where it took over a row
        past its day in the same statement, one more than that row's). An empty insert is
        followed by a fresh read, a new statement, within `READ_BACK_S`, never taken for "no
        row"; neither inserted nor found by then is `StoreBusy`. With `part_ids`, a row a part,
        each `reserved` (and any parts an expired row left, deleted first).
        An explicit empty sequence reserves zero effects. A single decision
        needs no child row."""
        keys, parts = self.tables
        claim = ids_claim()
        joined = " ".join(ids)
        count = 1 if part_ids is None else len(part_ids)
        children = part_ids if part_ids is not None and count > 1 else ()
        rows = [
            {"part": n, "id": part_id, "state": "reserved"} for n, part_id in enumerate(children)
        ]
        until = clock.monotonic() + READ_BACK_S
        named = (scope.org, scope.principal, hashed)
        while True:
            # One round trip with its `BEGIN` (the database's time, the parts a row past its day
            # left), one with its `COMMIT` (ADR-0038, W's (d)): the row inserted, or taken over
            # where past its day, and only then its parts written (`GUARD`).
            opening = [
                Read(
                    f"SELECT {self._now} AS now, p.part FROM (SELECT 1) t "
                    f"LEFT JOIN {parts} p ON p.org = ? AND p.principal = ? AND p.key_hash = ?",
                    named,
                )
            ]
            if part_ids is not None:
                # A hook can prove the generation it inserted even if the
                # returning row is lost on the way back from PostgreSQL.
                opening.append(
                    Read(
                        f"SELECT generation FROM {keys} WHERE org = ? AND principal = ? "
                        "AND key_hash = ?",
                        named,
                    )
                )
            expected = None
            try:
                with (
                    repeatable(),
                    self._db.session(exclusive=False, counter=True, reads=opening) as db,
                ):
                    now = int(db.found[0][0]["now"])
                    left = {int(r["part"]) for r in db.found[0] if r["part"] is not None}
                    row = (
                        *named,
                        fingerprint,
                        route,
                        "reserved",
                        0,
                        claim,
                        now + int(lease_s * 1000),
                        joined,
                        count,
                        result_kind,
                        None,
                        now,
                        now + int(ttl_s * 1000),
                    )
                    reserved = Insert(
                        keys, KEY_COLUMNS, (row,), taken_if_expired(keys, self._now), guard=True
                    )
                    writes = [*_parts_written(parts, named, children, left), reserved]
                    found = db.commit_with(writes, f"*, {self._now} AS now")
                    if db.counts is None and part_ids is not None:
                        prior = db.found[1]
                        generation = int(prior[0]["generation"]) + 1 if prior else 0
                        values = dict(zip(KEY_COLUMNS, row, strict=True))
                        expected = _row({**values, "generation": generation, "now": now}, rows)
            except ChainWriteDiverged:
                # The parts a row past its day left changed since the opening read them (the
                # retention job purged them): nothing kept, read again.
                found = []
            inserted = found[0] if found else None
            if inserted is not None:
                return _row(inserted, rows), True
            # The fresh read: a new statement, and so a new snapshot (READ COMMITTED).
            with self._db.session(exclusive=False) as db:
                read = self._read(db, scope, hashed)
            if read is not None and not read.expired:
                return read, expected is not None and expected.confirmed_by(read)
            if clock.monotonic() >= until:
                raise StoreBusy("row", "the key's row was neither inserted nor found")

    def take_over(
        self,
        scope: KeyScope,
        hashed: str,
        *,
        lease_s: float,
        observed: KeyRow | None = None,
    ) -> KeyRow | None:
        """Take a key over (one write, with its `COMMIT`): a row reserved past its lease, given
        back (`released`) or left part way (`partial`). A new owner has a live reservation
        with a new generation and token, only if the row still matches the opening read.
        Returns None when the row was not one to take."""
        keys, _ = self.tables
        named = (scope.org, scope.principal, hashed)
        claim = ids_claim()
        opening = [
            Read(
                f"SELECT state, generation, lease_until, claim, fingerprint, route, expires_at, "
                f"{self._now} AS now FROM {keys} "
                "WHERE org = ? AND principal = ? AND key_hash = ?",
                named,
            )
        ]
        with repeatable(), self._db.session(exclusive=False, counter=True, reads=opening) as db:
            if not db.found[0]:
                return None
            was = db.found[0][0]
            state, now, lease = str(was["state"]), int(was["now"]), int(was["lease_until"])
            if int(was["expires_at"]) <= now:
                return None
            if not ((state == "reserved" and lease <= now) or state in ("partial", "released")):
                return None
            generation = int(was["generation"])
            if observed is not None and (
                observed.generation,
                observed.claim,
                observed.fingerprint,
                observed.route,
            ) != (generation, was["claim"], was["fingerprint"], was["route"]):
                return None
            changed = (generation + 1, claim, now + int(lease_s * 1000), "reserved")
            taken = Update(
                keys,
                ("org", "principal", "key_hash"),
                ("generation", "claim", "lease_until", "state"),
                (
                    (
                        *named,
                        *changed,
                        generation,
                        state,
                        lease,
                        was["claim"],
                        was["fingerprint"],
                        was["route"],
                    ),
                ),
                compared=("generation", "state", "lease_until", "claim", "fingerprint", "route"),
                where=f"expires_at > {self._now}",
                guard=True,
            )
            db.commit_with([taken], "")
            lost = db.counts is None and observed is not None
            if not lost and db.counts != [1]:
                return None
        with self._db.session(exclusive=False) as db:
            found = self._read(db, scope, hashed)
        if lost and observed is not None:
            expected = replace(
                observed,
                generation=generation + 1,
                claim=claim,
                lease_until=changed[2],
                state="reserved",
            )
            return found if expected.confirmed_by(found) else None
        if (
            found is None
            or found.expired
            or found.state != "reserved"
            or found.generation != generation + 1
            or found.claim != claim
            or found.fingerprint != was["fingerprint"]
            or found.route != was["route"]
        ):
            return None
        return found

    def release(self, claim: Claim) -> bool:
        """Give a claim's row back, its ids kept (`released`), where its request committed
        nothing chained: one write, sent with its `COMMIT`, fenced by the claimant's
        generation. False: the row was not this claimant's to give back."""
        return self._ended(claim, "released")

    def acknowledge(self, claim: Claim) -> None:
        """Settle a masked or already satisfied request without taking the chain lock."""
        with repeatable(), self._db.session(exclusive=False, counter=True, reads=[]) as db:
            commit_reserved(claim, db, [])

    def partial(self, claim: Claim) -> bool:
        """A request that stopped part way: its row is `partial`, so the next with its key
        takes it over at once and does only the parts not committed."""
        return self._ended(claim, "partial")

    def _ended(self, claim: Claim, state: State) -> bool:
        """A reservation's row set `state`, its lease ended at the database's time: one write,
        sent with its `COMMIT`, where the claimant's generation still holds it `reserved`."""
        keys, _ = self.tables
        named = (claim.scope.org, claim.scope.principal, claim.key_hash)
        opening = [Read(f"SELECT {self._now} AS now")]
        with repeatable(), self._db.session(exclusive=False, counter=True, reads=opening) as db:
            ended_at = int(db.found[0][0]["now"])
            ended = Update(
                keys,
                ("org", "principal", "key_hash"),
                ("state", "lease_until"),
                ((*named, state, ended_at),),
                where=claim.owns(),
                where_params=claim.identity(),
                guard=True,
            )
            db.commit_with([ended], "")
            if db.counts is not None or claim.bound is None:
                return db.counts == [1]
        expected = replace(claim.bound, state=state, lease_until=ended_at)
        return expected.confirmed_by(self.look_up(claim.scope, claim.key_hash))

    def forget(self, claim: Claim) -> bool:
        """Delete a claim's row (and its parts), where nothing upstream was asked: a resend may
        then draw new ids. Fenced by the claimant's generation; one write, with its `COMMIT`."""
        keys, parts = self.tables
        named = (claim.scope.org, claim.scope.principal, claim.key_hash)
        opening = [
            Read(
                f"SELECT k.parts, p.part FROM {keys} k LEFT JOIN {parts} p ON p.org = k.org "
                "AND p.principal = k.principal AND p.key_hash = k.key_hash "
                "WHERE k.org = ? AND k.principal = ? AND k.key_hash = ?",
                named,
            )
        ]
        with repeatable(), self._db.session(exclusive=False, counter=True, reads=opening) as db:
            found = db.found[0]
            several = bool(found) and int(found[0]["parts"]) > 1  # a row of one part has none
            left = sorted(int(row["part"]) for row in found if row["part"] is not None)
            writes: list[Write] = [
                Delete(
                    keys,
                    ("org", "principal", "key_hash"),
                    (named,),
                    where=claim.owns(),
                    where_params=claim.identity(),
                    guard=True,
                )
            ]
            if several and left:
                key = ("org", "principal", "key_hash", "part")
                writes.append(Delete(parts, key, tuple((*named, n) for n in left), when=GUARD))
            db.commit_with(writes, "")
            if db.counts is not None:
                return db.counts[0] == 1
        # Forgetting precedes any effect. Absence can preserve this refusal
        # only, never provide authority for a call or a successful answer.
        return claim.bound is not None and self.look_up(claim.scope, claim.key_hash) is None

    def now_read(self, claim: Claim) -> Read:
        """Clock and current key in the existing opening, before route preconditions.

        On a busy reader use the hold writer's opening to recover the original
        answer too. No extra connection or late statement under the chain lock.
        """
        keys, _ = self.tables
        fields, joined = "", ""
        if claim.busy_hold:
            fields = (
                ", h.id AS hold_id, h.org AS hold_org, h.agent_id AS hold_agent_id, "
                "h.agent_digest AS hold_agent_digest, h.reason AS hold_reason, "
                "h.set_by AS hold_set_by, h.set_at AS hold_set_at"
            )
            joined = (
                " LEFT JOIN automation_holds h ON h.id = k.ids AND h.org = k.org "
                "AND k.result_kind = 'hold' AND k.state = 'committed'"
            )
        return Read(
            f"SELECT {self._now} AS now, k.*{fields} FROM (SELECT 1 AS one) base "
            f"LEFT JOIN {keys} k ON k.org = ? AND k.principal = ? AND k.key_hash = ?{joined}",
            (claim.scope.org, claim.scope.principal, claim.key_hash),
        )

    def reservation(self, claim: Claim, answered: Sequence[str], now: int) -> Insert:
        """Reserve a claim's key inside the route's one chained write (ADR-0038): its key inserted
        `committed`, its ids those the answer names (`answered`), stamped with the database's
        time its opening read (`now`), a row past its day taken over; the list's guard, which
        every other write of the list is conditioned on (`GUARD`). Short (another request's row
        within its day), the session is fenced and writes nothing: `KeyRaced` (`settled`)."""
        keys, _ = self.tables
        row = (
            claim.scope.org,
            claim.scope.principal,
            claim.key_hash,
            claim.fingerprint,
            claim.route,
            "committed",
            0,
            claim.owner,
            now,
            " ".join(answered),
            1,
            claim.committed_kind or claim.result_kind,
            claim.status,
            now,
            now + int(KEY_TTL_S * 1000),
        )
        return Insert(keys, KEY_COLUMNS, (row,), taken_if_expired(keys, self._now), guard=True)

    @staticmethod
    def settled(claim: Claim, answered: Sequence[str], *, fenced: bool) -> None:
        """What a converted write's reservation (`reservation`) found once it committed:
        fenced, another request's row met it and nothing was written (`KeyRaced`); else the
        key is committed with the write, its ids `answered`."""
        if fenced:
            claim.raced = True
            raise KeyRaced("another request with this key was answered first")
        claim.answered_ids = tuple(answered)
        claim.committed = True

    def purge(self, *, batch: int = PURGE_BATCH) -> int:
        """Delete up to `batch` expired rows and their parts, oldest first: the retention job's,
        in batches, by the index on `expires_at`, on the unchained pool (never the counters',
        whose connections a decision's rate and quota wait for). First bound the child
        pages separately. Only remove parents with no remaining parts."""
        if batch <= 0:
            return 0
        batch = min(batch, (MAX_WRITE_PARAMETERS - 1) // 3)
        keys, parts = self.tables
        chosen = (
            f"SELECT org, principal, key_hash FROM {keys} WHERE expires_at <= {self._now} "
            "ORDER BY expires_at, org, principal, key_hash LIMIT ?"
        )
        # Take the parent only in the statement sent with COMMIT. A renewal that
        # holds it keeps its children. A concurrent janitor can safely pass it.
        lock = " FOR UPDATE SKIP LOCKED" if self._db.kind == "postgres" else ""
        expired = (
            f"EXISTS (SELECT 1 FROM {keys} k WHERE k.org = {parts}.org "
            f"AND k.principal = {parts}.principal AND k.key_hash = {parts}.key_hash "
            f"AND k.expires_at <= {self._now}{lock})"
        )
        key = ("org", "principal", "key_hash", "part")
        page = MAX_WRITE_PARAMETERS // len(key)
        # Pin the batch once. If another writer renews or removes one of these
        # keys while we clear children, never substitute a different parent.
        with self._db.unchained([Read(chosen, (batch,))]) as db:
            gone = tuple((row["org"], row["principal"], row["key_hash"]) for row in db.found[0])
        if not gone:
            return 0
        marks = ", ".join("(?, ?, ?)" for _ in gone)
        opening = [
            Read(
                f"SELECT org, principal, key_hash, part FROM {parts} "
                f"WHERE (org, principal, key_hash) IN (VALUES {marks}) LIMIT ?",
                (*[value for named in gone for value in named], page),
            )
        ]
        # Every reservation's children fit in one page (inserting one
        # requires more parameters than deleting it). Bound work under churn.
        for _ in range(batch):
            with self._db.unchained(opening) as db:
                doomed = tuple(
                    (row["org"], row["principal"], row["key_hash"], int(row["part"]))
                    for row in db.found[0]
                )
                if not doomed:
                    break
                db.commit_with([Delete(parts, key, doomed, where=expired, guard=True)], "")
                if len(doomed) < page or not db.counts or not db.counts[0]:
                    break
        with self._db.unchained([]) as db:
            purged = Delete(
                keys,
                ("org", "principal", "key_hash"),
                gone,
                where=(
                    f"expires_at <= {self._now} AND NOT EXISTS (SELECT 1 FROM {parts} p "
                    f"WHERE p.org = {keys}.org AND p.principal = {keys}.principal "
                    f"AND p.key_hash = {keys}.key_hash)"
                ),
                guard=True,
            )
            db.commit_with([purged], "")
            if db.counts is None:
                raise PartlyDone("connection")
            return db.counts[0]


def _parts_written(
    parts: str, named: tuple[str, str, str], part_ids: Sequence[str], left: set[int]
) -> list[Write]:
    """A reservation's parts (`IdempotencyKeys.reserve`), each `reserved` with its id, written
    only where the reservation's row is (`GUARD`): those a row past its day left set anew, the
    others inserted, and those past the new count deleted."""
    key = ("org", "principal", "key_hash", "part")
    each = [(*named, n, part_id, "reserved") for n, part_id in enumerate(part_ids)]
    kept = tuple(row for row in each if row[3] in left)
    made = tuple(row for row in each if row[3] not in left)
    gone = tuple((*named, n) for n in sorted(left) if n >= len(part_ids))
    written: list[Write] = []
    if kept:
        written.append(Update(parts, key, ("id", "state"), kept, when=GUARD))
    if gone:
        written.append(Delete(parts, key, gone, when=GUARD))
    if made:
        written.append(Insert(parts, (*key, "id", "state"), made, when=GUARD))
    return written


def ids_claim() -> str:
    """A claim's random id, new at each reservation and takeover: the system's randomness, never
    a seeded draw (`core/ids.py`), so a simulation's records keep their order of draws."""
    return secrets.token_hex(8)
