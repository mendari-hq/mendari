# SPDX-License-Identifier: Apache-2.0
"""A decision's record in two round trips (ADR-0033, stage 1): what does not depend on the
chain's head made before its lock (`_Decisions._prepared`), the head and the facts the write
depends on read in the message that takes the lock (`_opening_read`), and every row written in
one statement sent with `COMMIT` (`_write`, `Session.commit_with`).

- **Property 1.** Over decisions of every shape (organizations, agents, outcomes; PHI `off`,
  `hash` and `encrypt`; 0 to 5 texts and actions; linked or not; a hash key new to the database
  or not), with ids, salts and nonces seeded and the chain's time pinned, the new write leaves
  every table as main's path does (`main_record`, kept here as the reference with main's own
  helpers and SQL, so that a slip in what only the new write runs, a note's, a usage row's or
  the chain's hashing, is caught), byte for byte; its events' `seq` order is their hash order;
  and `verify` passes. Planted fault PF-8, a chained row in a sibling statement, is caught by
  it. Nothing is made canonical under the chain's lock.
- **A fact that refuses the write** (the database's protection, the key's retirement), set
  after the record's first check, is read in the lock's message and refuses as it did, with
  nothing written.
- **After `commit_with`** nothing runs on the session, on either database, and nothing after
  takes the write back.
- **The look-up, on Postgres**: a cut of the first round trip is `StoreBusy` and keeps nothing,
  and the next try records; a cut after the write was sent, which the server completes, is
  answered as recorded on the first try, in one exclusive session; one whose backend the
  look-up ends is `StoreBusy`, keeps nothing, and the next try records (planted fault PF-7, a
  cut taken as kept without the look-up, is caught there); a look-up that cannot run is the
  driver's error; a connection found closed sends nothing and looks nothing up; and a write
  larger than a socket takes has left whole when `db.commit.sent` is reached. Through a pooler
  as well (`MENDARI_TEST_POOLER_URL`, PgBouncer in transaction mode): the backend's id is the
  server's, and a cut is looked up as it is straight.
- **A try that meets its own decision** is answered as recorded; one whose record changed, or
  that cannot read it back, is the driver's refusal; another table's refusal of a unique key is
  never read back.
- **The kept head** is the table's head after every append, by table; no savepoint in `src/`.
- **The writer pin** reads a Postgres record's tables, columns, kinds and payload keys as
  SQLite's.

SQLite and Postgres. Every message and text is synthetic."""

from __future__ import annotations

import ast
import base64
import itertools
import json
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from mendari import Agent, AuditStore, Decision
from mendari.core import clock, failpoints, ids, tenancy
from mendari.core import db as db_module
from mendari.core.actions import ActionResult
from mendari.core.audit import Answering, _base, _chain, _decisions, _notes, _usage
from mendari.core.audit._base import SALT_BYTES, _canonical, _now, _sha_of_canonical
from mendari.core.audit._decisions import _take_evidence, answer_commitment
from mendari.core.audit._notes import _commitment
from mendari.core.audit._schema import (
    _APPEND_BATCH,
    _REVIEWABLE,
    DEPLOYMENT_KINDS,
    ENGINE_SCHEMA,
    GENESIS,
    HASH_EPOCH,
    KEYS_CHAIN,
    NO_BASIS,
    RECORD_FORMAT,
    RETIRED,
    USAGE_PURPOSES,
)
from mendari.core.db import (
    BYTES_OVER,
    Insert,
    PostgresBackend,
    PostgresSession,
    Session,
    SqliteSession,
)
from mendari.core.decision import DecisionResult, kept_as_json
from mendari.core.phi import PhiPolicy, key_id
from mendari.core.spec import Effect, Outcome
from mendari.core.workflow_runs import RunLink, Upstream
from mendari.errors import MendariError, StoreBusy
from mendari.hub import registry as hub_registry
from mendari.providers.base import Metered
from tests.conftest import (
    _WORKER_DB_LOCK,
    INPUT_HASH_KEY,
    PHI_KEY,
    POSTGRES_URL,
    ROOT,
    message,
    postgres_target,
)
from tests.sim.planted import WRITE_FAULTS
from tests.support.writer_pin import keys_of

BACKENDS = ["sqlite", "postgres"]
# A pooler in front of the test server (PgBouncer, transaction mode), any database name passed on.
POOLER_URL = os.environ.get("MENDARI_TEST_POOLER_URL", "").strip()
# The instant every clock reads while a property's example runs: the chain's time, a note's, the
# usage's day. Main's path read the database's time again for each kind of event; pinned, both
# paths stamp alike (ADR-0033, point 6).
PINNED = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
TEXT = "Synthetic: a refill of the blood pressure tablets, please."
MODES: dict[str, PhiPolicy] = {
    "off": PhiPolicy(),
    "off, keyed": PhiPolicy(hash_key=INPUT_HASH_KEY),
    "hash": PhiPolicy(mode="hash", hash_key=INPUT_HASH_KEY),
    "encrypt": PhiPolicy(mode="encrypt", key=PHI_KEY, hash_key=INPUT_HASH_KEY),
}
# Statements that would make a savepoint, which a session's kept head would not follow back.
SAVEPOINTS = ("SAVEPOINT ", "ROLLBACK TO ")


# -- main's path, the reference ---------------------------------------------------------------
#
# Main's `_Decisions.record` (4c39222c) with each helper of its own that this change touched,
# as main wrote it (`git show 4c39222c:src/mendari/core/audit/`): the reference shares none of
# the new write's code for a note, a usage row or a chained event, so a slip in one of those
# (`_made_note`, `usage_rows`, `_hashed`) is a difference here
# (`test_a_slip_in_what_only_the_new_write_runs_is_caught`). It shares what this change left
# as it was: canonical JSON and its digest, the chain's hash, a note's commitment, the PHI
# seals, a payload's organization (`_bound`) and the record's own shape (`to_record`,
# `_take_evidence`).

PROTECTED_REFUSAL = (
    "This database is protected (first kept under PHI mode {}): run with the deployment's PHI "
    "mode, hash or encrypt, and its keys. A protected database never takes plaintext again."
)


def main_refuse_plaintext(store: AuditStore, db: Session | None = None) -> None:
    """Main's `refuse_plaintext` (no session) and `_refuse_plaintext` (in `db`)."""
    if store.phi.mode != "off":
        return
    if store.protected is None:
        store.protected = store._protected() if db is None else store._protected_on(db)
    if store.protected:
        raise MendariError(PROTECTED_REFUSAL.format(store.protected))


def main_refuse_retired(store: AuditStore, db: Session) -> None:
    """Main's `_refuse_retired`."""
    if store.phi.mode != "encrypt":
        return
    current = key_id(store.phi.key)
    if db.one("SELECT name FROM settings WHERE name = ?", (RETIRED + current,)):
        raise MendariError(f"This deployment's PHI key {current} was retired by a key rotation")


def main_chain_head(db: Session) -> tuple[str | None, str]:
    """Main's `chain_head`: the head and the database's time, read each time it is asked."""
    now = (
        """to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.MS"+00:00"')"""
        if db.kind == "postgres"
        else "strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')"
    )
    row = db.one(
        f"SELECT h.seq, h.hash, h.created_at, {now} AS db_now FROM (SELECT 1) AS seed LEFT JOIN "
        "(SELECT seq, hash, created_at FROM audit_events ORDER BY seq DESC LIMIT 1) AS h ON TRUE"
    )
    assert row is not None
    return row["hash"], clock.chain_timestamp(row["created_at"], row["db_now"])


def main_append_many(db: Session, event: str, entries: list[tuple[str, Any]]) -> None:
    """Main's `_append_many`: its checks, a read of the head, each payload made canonical and
    hashed after the one before, and one insert (per `_APPEND_BATCH` rows)."""
    if not entries:
        return
    separator = _chain._SEPARATOR
    if separator in event or any(separator in decision_id for decision_id, _ in entries):
        raise ValueError("an event's kind or subject never holds the chain's separator")
    if not db.exclusive:
        raise RuntimeError("the audit chain is appended to in an exclusive session only")
    if event not in DEPLOYMENT_KINDS:
        for _, payload in entries:
            if not (isinstance(payload, Mapping) and "org" in payload):
                raise ValueError(f"a {event} event names its organization: chain it bound")
    head, created_at = main_chain_head(db)
    prev = head or GENESIS
    rows = []
    for decision_id, payload in entries:
        body = _canonical(payload)
        digest = _chain._chain_hash(prev, decision_id, event, body, created_at)
        rows.append((decision_id, event, body, created_at, prev, digest))
        prev = digest
    for start in range(0, len(rows), _APPEND_BATCH):
        batch = rows[start : start + _APPEND_BATCH]
        marks = ", ".join("(?, ?, ?, ?, ?, ?, ?)" for _ in batch)
        db.all(
            "INSERT INTO audit_events (decision_id, event, payload, created_at, prev_hash, "
            f"hash, writer) VALUES {marks} RETURNING seq",
            [value for row in batch for value in (*row, ENGINE_SCHEMA.version)],
        )


def main_keep_note(
    store: AuditStore, db: Session, decision_id: str, event: str, text: str | None
) -> dict[str, str] | None:
    """Main's `_keep_note`: refused as main refused, then made and written in the session."""
    if text is None:
        return None
    main_refuse_plaintext(store, db)
    if store.phi.mode == "encrypt":
        main_refuse_retired(store, db)
    note_id = str(ids.uuid4())
    salt = ids.token_bytes(SALT_BYTES)
    body = {"salt": base64.b64encode(salt).decode(), "text": text}
    sealed = (
        store.phi.seal_note(note_id, decision_id, body)
        if store.phi.mode == "encrypt"
        else _canonical(body)
    )
    db.all(
        "INSERT INTO notes (id, decision_id, event, org, created_at, sealed) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (note_id, decision_id, event, tenancy.current() or tenancy.DEFAULT_ORG, _now(), sealed),
    )
    return {"id": note_id, "sha256": _commitment(salt, text)}


def main_add_usage(db: Session, org: str, purpose: str, usage: Mapping[str, Metered]) -> None:
    """Main's `_add_usage`: one upsert for each provider type that made a call."""
    assert purpose in USAGE_PURPOSES
    day = clock.today().isoformat()
    for provider_type, metered in sorted(usage.items()):
        if not metered.calls:
            continue
        db.all(
            "INSERT INTO usage_ledger (day, org, provider_type, purpose, calls, priced_calls, "
            "input_tokens, output_tokens, cost_usd) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (day, org, provider_type, purpose) DO UPDATE SET "
            "calls = usage_ledger.calls + excluded.calls, "
            "priced_calls = usage_ledger.priced_calls + excluded.priced_calls, "
            "input_tokens = usage_ledger.input_tokens + excluded.input_tokens, "
            "output_tokens = usage_ledger.output_tokens + excluded.output_tokens, "
            "cost_usd = usage_ledger.cost_usd + excluded.cost_usd",
            (
                day,
                org,
                provider_type,
                purpose,
                metered.calls,
                metered.priced,
                metered.input_tokens,
                metered.output_tokens,
                metered.cost_usd,
            ),
        )


def main_mark_hash_epoch(store: AuditStore, db: Session) -> str | None:
    """Main's `_mark_hash_epoch`."""
    current = key_id(store.phi.hash_key)
    if store._hash_epoch == current:
        return None
    added = db.all(
        "INSERT INTO settings (name, value) VALUES (?, ?) ON CONFLICT (name) DO NOTHING "
        "RETURNING name",
        (HASH_EPOCH + current, _now()),
    )
    if added:
        main_append_many(db, "input_hash.epoch", [(KEYS_CHAIN, {"key_id": current})])
    return current


# The answer's salt every record here is committed with (ADR-0039), so both paths chain alike.
ANSWER = Answering(bytes(range(32)))


def main_record(
    store: AuditStore,
    result: DecisionResult,
    inputs: Mapping[str, Any],
    *,
    store_input: str = "full",
    answer: Answering = ANSWER,
) -> None:
    """Main's `_Decisions.record` (4c39222c), the reference the new write is held to: every row
    in a statement of its own under the lock, the head read again for each kind of event, on
    main's own helpers (above); its `decision.created` holds the answer's commitment since
    ADR-0039 (`answer`)."""
    inputs = kept_as_json(inputs)
    record = result.to_record()
    keep = store_input == "full" and store.phi.mode != "hash"
    in_record = keep and store.phi.mode == "off"
    if in_record:
        main_refuse_plaintext(store)
    record["input"] = dict(inputs) if in_record else None
    evidence = {} if in_record else _take_evidence(record)
    status = "pending" if result.outcome.value in _REVIEWABLE else "not_required"
    org = tenancy.current() or tenancy.DEFAULT_ORG
    # mendari-engine/6 (record /2): what a direct call's record keeps since, the omission
    # `no_basis` and the record's format (`_decisions._with_member`), as main's path now writes.
    record["policy_replay"] = json.loads(NO_BASIS)
    record["record_format"] = RECORD_FORMAT
    kept_record = _canonical(record)
    with store._db.session(exclusive=True) as db:
        if in_record:
            main_refuse_plaintext(store, db)
        if keep and store.phi.mode == "encrypt":
            main_refuse_retired(store, db)
        epoch = main_mark_hash_epoch(store, db) if store.phi.hash_key else None
        run = result.workflow_run
        db.all(
            "INSERT INTO decisions (id, created_at, agent_id, agent_version, outcome, "
            "recommendation, priority, confidence, latency_ms, cost_usd, record, "
            "review_status, org, refused, provider_errors, workflow_run_id, after_ids, "
            "agent_digest, held_from) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                result.id,
                result.created_at,
                result.agent_id,
                result.agent_version,
                result.outcome.value,
                result.recommendation,
                result.priority.value,
                result.confidence,
                result.latency_ms,
                result.cost_usd,
                kept_record,
                status,
                org,
                int(result.rejected),
                len(result.errors),
                None if run is None else run.id,
                None if run is None else _canonical(list(run.after)),
                result.agent_digest,
                None if result.held_from is None else result.held_from.value,
            ),
        )
        created: dict[str, Any] = {
            "record_sha256": _sha_of_canonical(kept_record),
            "answer_sha256": answer_commitment(result, answer),
        }
        requester = tenancy.requester()
        if requester is not None:
            created["requested_by"] = requester
        main_append_many(db, "decision.created", [(result.id, store._bound(created, org))])
        written = sorted(result.outputs.items()) if status == "pending" else []
        held = [
            (
                result.id,
                store._bound(
                    {
                        "output": name,
                        "note_ref": main_keep_note(store, db, result.id, "output.held", text)
                        if keep
                        else None,
                    },
                    org,
                ),
            )
            for name, text in written
        ]
        main_append_many(db, "output.held", held)
        proposed = [
            (
                result.id,
                store._bound(
                    {
                        **action.chained(),
                        "note_ref": main_keep_note(
                            store, db, result.id, "action.proposed", action.kept()
                        )
                        if keep
                        else None,
                    },
                    org,
                ),
            )
            for action in result.actions or ()
        ]
        main_append_many(db, "action.proposed", proposed)
        main_add_usage(db, org, "decision", result.usage)
        if keep and store.phi.mode == "encrypt":
            db.all(
                "INSERT INTO decision_inputs (decision_id, created_at, ciphertext, details) "
                "VALUES (?, ?, ?, ?)",
                (
                    result.id,
                    result.created_at,
                    store.phi.encrypt(result.id, dict(inputs)),
                    store.phi.seal_details(result.id, {"evidence": evidence}) if evidence else None,
                ),
            )
    if epoch is not None:
        store._hash_epoch = epoch


# -- decisions of every shape -----------------------------------------------------------------


@dataclass(frozen=True)
class Shape:
    """One decision's shape, and the store it is recorded in: its PHI mode (`MODES`), how many
    decisions it holds already (recorded alike in both stores; a linked decision follows the
    first of them, the root of its workflow run) and whether the process remembers its input
    hash key's epoch."""

    mode: str = "off"
    store_input: str = "full"
    org: str | None = None
    requester: str | None = None
    agent: int = 0
    outcome: Outcome = Outcome.HUMAN_REVIEW
    texts: int = 0
    actions: tuple[str, ...] = ()
    linked: bool = False
    shadow: bool = False
    usage: tuple[tuple[str, int], ...] = ()
    earlier: int = 0
    remembered: bool = True
    seed: int = 0


@st.composite
def shapes(draw: st.DrawFn) -> Shape:
    linked = draw(st.booleans())
    return Shape(
        mode=draw(st.sampled_from(sorted(MODES))),
        store_input=draw(st.sampled_from(["full", "hash"])),
        org=draw(st.sampled_from([None, "default", "org-a"])),
        requester=draw(st.sampled_from([None, "user:u-1"])),
        agent=draw(st.integers(0, 1)),
        outcome=draw(st.sampled_from(list(Outcome))),
        texts=draw(st.integers(0, 5)),
        actions=tuple(
            draw(st.lists(st.sampled_from(["held", "free", "released", "undeclared"]), max_size=5))
        ),
        linked=linked,
        shadow=draw(st.booleans()),
        usage=tuple(
            draw(
                st.lists(
                    st.tuples(st.sampled_from(["agent", "judge", "llm"]), st.integers(0, 2)),
                    max_size=2,
                    unique_by=lambda pair: pair[0],
                )
            )
        ),
        earlier=draw(st.integers(1 if linked else 0, 2)),
        remembered=draw(st.booleans()),
        seed=draw(st.integers(0, 2**16)),
    )


def an_id(*parts: int) -> str:
    """A decision's or an action's id, made from numbers: the same each time."""
    number = 0
    for part in parts:
        number = number * 1_000_003 + part + 1
    return str(uuid.UUID(int=number, version=4))


def an_action(kind: str, n: int, seed: int) -> ActionResult:
    """A proposal as the agent's answer carries it: a held contact (with or without free
    text), a released read, or an action the manifest does not declare."""
    declared = kind != "undeclared"
    effect = {"held": Effect.CONTACT, "free": Effect.CONTACT, "released": Effect.READ}.get(kind)
    disposition, reason = {
        "held": ("held", "awaiting_review"),
        "free": ("held", "awaiting_review"),
        "released": ("released", "with_decision"),
    }.get(kind, ("blocked", "undeclared"))
    return ActionResult(
        id=an_id(seed, 900 + n),
        name={"released": "look_up_medications"}.get(kind, "send_reply" if declared else "fax"),
        effect=effect,
        declared=declared,
        disposition=disposition,  # type: ignore[arg-type]
        reason=reason,  # type: ignore[arg-type]
        arguments={"message": f"Synthetic reply {n}."} if kind == "free" else {},
        arguments_hash=f"sha256:{n:064x}",
        free_text=kind == "free",
    )


def shaped(base: DecisionResult, shape: Shape, n: int) -> DecisionResult:
    """`base` made into the decision `shape` says, the `n`th of its store."""
    agent = (
        (base.agent_id, base.agent_version, base.agent_digest)
        if shape.agent == 0
        else ("mendari-test/clinical-review", "2.0.0", "sha256:" + "ab" * 32)
    )
    run = None
    if shape.linked:  # after the store's first decision, the root of the run
        root = an_id(shape.seed, EARLIER)
        state = "settled" if shape.outcome is Outcome.AUTO else "waits"
        run = RunLink(id=root, after=(root,), upstream=(Upstream(root, state, "same"),))
    return replace(
        base,
        id=an_id(shape.seed, n),
        agent_id=agent[0],
        agent_version=agent[1],
        agent_digest=agent[2],
        outcome=shape.outcome,
        workflow_run=run,
        held_from=Outcome.AUTO if shape.shadow else None,
        outputs={f"text_{k}": f"Synthetic text {k} of decision {n}." for k in range(shape.texts)},
        actions=tuple(an_action(kind, k, shape.seed) for k, kind in enumerate(shape.actions))
        or None,
        usage={
            kind: Metered(
                calls=calls,
                priced=calls,
                input_tokens=7 * calls,
                output_tokens=3 * calls,
                cost_usd=0.0013 * calls,
            )
            for kind, calls in shape.usage
        },
    )


# The number of a store's first decision before the one a shape is about (`shaped`).
EARLIER = 100


@pytest.fixture(scope="module")
def base(triage_agent: Agent) -> DecisionResult:
    """A decision of the triage fixture, which each shape is made from."""
    return Decision(triage_agent)(message(TEXT))


# -- two stores, written alike ----------------------------------------------------------------


@contextmanager
def a_target(kind: str, folder: Path) -> Iterator[str]:
    """An empty database: a SQLite file in `folder`, or a Postgres schema of its own."""
    if kind == "sqlite":
        yield str(folder / f"{uuid.uuid4().hex}.db")
        return
    with postgres_target() as url:
        yield url


@contextmanager
def pinned(seed: int) -> Iterator[None]:
    """Every id, salt and nonce from `seed`, and every clock at `PINNED`, the chain's too."""
    with (
        ids.seeded(seed),
        clock.override(utc=lambda: PINNED, monotonic=time.monotonic, chain_uses_clock=True),
    ):
        yield


def tables_of(store: AuditStore) -> dict[str, list[str]]:
    """Every row of every table, as text: the chain's by `seq`, the others sorted."""
    with store._db.session(exclusive=False) as db:
        if store.backend == "sqlite":
            names = [
                row["name"]
                for row in db.all(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name NOT LIKE 'sqlite_%'"
                )
            ]
        else:
            names = [
                row["table_name"]
                for row in db.all(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = current_schema()"
                )
            ]
        found: dict[str, list[str]] = {}
        for name in sorted(names):
            order = " ORDER BY seq" if name == "audit_events" else ""
            rows = [
                json.dumps(row, sort_keys=True, default=repr)
                for row in db.all(f'SELECT * FROM "{name}"{order}')
            ]
            found[name] = rows if order else sorted(rows)
        return found


def out_of_order(store: AuditStore) -> list[str]:
    """Where the chain's `seq` order is not its hash order: an event whose `prev_hash` is not
    the hash of the event before it by `seq`."""
    with store._db.session(exclusive=False) as db:
        rows = db.all("SELECT seq, prev_hash, hash FROM audit_events ORDER BY seq")
    return [
        f"seq order is not hash order at seq {row['seq']}"
        for before, row in itertools.pairwise(rows)
        if row["prev_hash"] != before["hash"]
    ]


def written_alike(kind: str, shape: Shape, base: DecisionResult, folder: Path) -> list[str]:
    """The decision `shape` says, recorded by main's path in one store and by the new write in
    another, each holding the same decisions before it: what differs, table by table, where
    the new chain's order is not its hash order, and whether it verifies."""
    phi = MODES[shape.mode]
    inputs = message(TEXT)
    with ExitStack() as stack:
        stores = []
        for _ in range(2):
            target = stack.enter_context(a_target(kind, folder))
            with pinned(shape.seed):
                stores.append(stack.enter_context(AuditStore(target, phi=phi)))
        reference, built = stores
        with tenancy.acting_for(shape.org, shape.requester):
            for n in range(shape.earlier):
                for store in stores:
                    with pinned(shape.seed + n + 1):
                        store.record(
                            shaped(base, replace(shape, linked=False), EARLIER + n),
                            inputs,
                            answer=ANSWER,
                        )
            if not shape.remembered:  # as a process that has not seen the key's epoch
                reference._hash_epoch = built._hash_epoch = None
            result = shaped(base, shape, 0)
            with pinned(shape.seed + 50):
                main_record(reference, result, inputs, store_input=shape.store_input)
            with pinned(shape.seed + 50):
                built.record(result, inputs, store_input=shape.store_input, answer=ANSWER)  # type: ignore[arg-type]
        want, got = tables_of(reference), tables_of(built)
        problems = [
            f"{name}: main's path wrote {want.get(name)}, the new write {got.get(name)}"
            for name in sorted(set(want) | set(got))
            if want.get(name) != got.get(name)
        ]
        problems += out_of_order(built)
        if built.verify()["ok"] is not True:
            problems.append("verify")
        return problems


# -- property 1 -----------------------------------------------------------------------------


@pytest.mark.parametrize("kind", BACKENDS)
@settings(
    max_examples=40,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)
@given(shape=shapes())
def test_the_write_leaves_every_table_as_main_s_path_does(
    kind: str, shape: Shape, base: DecisionResult, tmp_path_factory: pytest.TempPathFactory
) -> None:
    if kind == "postgres" and not POSTGRES_URL:
        pytest.skip("set MENDARI_TEST_DATABASE_URL to run the Postgres backend tests")
    assert written_alike(kind, shape, base, tmp_path_factory.mktemp("written")) == []


# A decision that chains several events, the epoch's first: what a sibling statement reorders.
SEVERAL = Shape(
    mode="encrypt",
    outcome=Outcome.HUMAN_REVIEW,
    texts=2,
    actions=("held", "released"),
    usage=(("agent", 1),),
    seed=11,
)


def test_a_chained_row_in_a_sibling_statement_is_caught(
    base: DecisionResult, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Planted fault PF-8 (`tests/sim/planted.py`): the write's first chained row, the input
    hash key's epoch, sent in a statement of its own beside the others. Postgres runs it after
    the main statement, so its `seq` follows theirs: property 1 sees the chain's order, and
    `verify` too. Unchanged, the same decision is written as main's path writes it. Since
    ADR-0038 the list itself refuses a chained row outside its last insert (`_chain_last`),
    and a second insert of one table (`_same_table`), before anything is sent; with both rules
    lifted, the property still catches the fault."""
    if not POSTGRES_URL:
        pytest.skip("set MENDARI_TEST_DATABASE_URL to run the Postgres backend tests")
    assert written_alike("postgres", SEVERAL, base, tmp_path) == []
    WRITE_FAULTS["PF-8"](monkeypatch)
    with pytest.raises(ValueError, match="a chain's rows are written by one insert"):
        written_alike("postgres", SEVERAL, base, tmp_path)
    monkeypatch.setattr(db_module, "_chain_last", lambda writes: None)
    with pytest.raises(ValueError, match="one insert of a list writes audit_events"):
        written_alike("postgres", SEVERAL, base, tmp_path)
    monkeypatch.setattr(db_module, "_same_table", lambda writes: None)
    problems = written_alike("postgres", SEVERAL, base, tmp_path)
    assert "verify" in problems
    assert any(problem.startswith("seq order is not hash order") for problem in problems)
    assert any(problem.startswith("audit_events:") for problem in problems)


@pytest.mark.parametrize(
    "slip", ["a note's columns", "a usage row's values", "a chained row's time"]
)
@pytest.mark.parametrize("kind", BACKENDS)
def test_a_slip_in_what_only_the_new_write_runs_is_caught(
    kind: str, slip: str, base: DecisionResult, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reference runs none of the code the new write makes its rows with (main's helpers,
    above): a slip planted in a note's row (`_made_note`: its kind and organization swapped), a
    usage row (`usage_rows`: its input and output tokens swapped) or a chained row (`_hashed`:
    its time a millisecond off), each wherever the code calls it, is a difference in that
    table between the two stores."""
    if kind == "postgres" and not POSTGRES_URL:
        pytest.skip("set MENDARI_TEST_DATABASE_URL to run the Postgres backend tests")
    if slip == "a note's columns":
        made = _notes._Notes._made_note

        def swapped(self: Any, decision_id: str, event: str, text: str, **given: Any) -> Any:
            row, note_ref = made(self, decision_id, event, text, **given)
            note_id, decided, kind_of, org, created, sealed = row
            return (note_id, decided, org, kind_of, created, sealed), note_ref

        monkeypatch.setattr(_notes._Notes, "_made_note", swapped)
        table = "notes"
    elif slip == "a usage row's values":
        rows_of = _usage.usage_rows

        def misplaced(org: str, purpose: str, usage: Mapping[str, Metered]) -> Any:
            return [(*row[:5], row[6], row[5], row[7]) for row in rows_of(org, purpose, usage)]

        for module in (_usage, _decisions):
            monkeypatch.setattr(module, "usage_rows", misplaced)
        table = "usage_ledger"
    else:
        hashed = _chain._hashed

        def late(entries: Any, head: str | None, created_at: str) -> Any:
            return [
                (*row[:3], f"{row[3]}+late", *row[4:]) for row in hashed(entries, head, created_at)
            ]

        for module in (_chain, _decisions):
            monkeypatch.setattr(module, "_hashed", late)
        table = "audit_events"
    problems = written_alike(kind, SEVERAL, base, tmp_path)
    assert any(problem.startswith(f"{table}:") for problem in problems), problems


# -- a fact that refuses the write ------------------------------------------------------------


def at_the_lock(act: Callable[[], None]) -> Callable[[str, Mapping[str, Any]], None]:
    """A fail point's action that does `act` once, as an exclusive session is about to take
    the chain's lock: after the record's own first check, before its read."""
    done: list[bool] = []

    def action(name: str, context: Mapping[str, Any]) -> None:
        if context.get("lock") and not done:
            done.append(True)
            act()

    return action


def decisions_in(store: AuditStore) -> tuple[int, int]:
    """How many decisions and chained events the store holds."""
    with store._db.session(exclusive=False) as db:
        decided = db.one("SELECT COUNT(*) AS n FROM decisions")
        chained = db.one("SELECT COUNT(*) AS n FROM audit_events")
    assert decided is not None and chained is not None
    return int(decided["n"]), int(chained["n"])


def test_a_database_protected_as_the_record_waits_for_the_lock_refuses_it(
    db_target: str, base: DecisionResult
) -> None:
    """Protected after the record's first check (another deployment opened the database under
    `encrypt`): the lock's message reads the mark, and the record is refused as it was, with
    nothing written."""
    with AuditStore(db_target) as store:
        assert store.protected is None
        before = decisions_in(store)

        def protect() -> None:
            AuditStore(db_target, phi=MODES["encrypt"]).close()

        with (
            failpoints.install({"db.session.open": at_the_lock(protect)}),
            pytest.raises(MendariError, match="This database is protected"),
        ):
            store.record(shaped(base, Shape(seed=3), 0), message(TEXT))
        assert decisions_in(store) == before and store.protected == "encrypt"


def test_a_key_retired_as_the_record_waits_for_the_lock_refuses_it(
    db_target: str, base: DecisionResult
) -> None:
    """Retired after the record's first check (a rotation began): the lock's message reads the
    mark, and nothing is sealed under the retired key, nor written."""
    with AuditStore(db_target, phi=MODES["encrypt"]) as store:
        before = decisions_in(store)

        def retire() -> None:
            with (
                AuditStore(db_target, phi=MODES["encrypt"]) as other,
                other._db.session(exclusive=True) as db,
            ):
                db.all(
                    "INSERT INTO settings (name, value) VALUES (?, ?)",
                    (RETIRED + key_id(PHI_KEY), "2026-12-06T12:00:00.000Z"),
                )

        with (
            failpoints.install({"db.session.open": at_the_lock(retire)}),
            pytest.raises(MendariError, match="was retired by a key rotation"),
        ):
            store.record(shaped(base, Shape(mode="encrypt", seed=4), 0), message(TEXT))
        assert decisions_in(store) == before


# -- a try that meets its own decision ------------------------------------------------------------


def test_a_try_that_meets_its_own_decision_is_answered_as_recorded(
    db_target: str, base: DecisionResult
) -> None:
    """A unique key's refusal on the decision's own row is read back: the record stored is the
    one this try would write, so it is answered as recorded, with nothing written twice; a
    record that changed is the driver's refusal."""
    with AuditStore(db_target) as store:
        result = shaped(base, Shape(texts=1, actions=("held",), seed=5), 0)
        store.record(result, message(TEXT))
        kept = decisions_in(store)
        store.record(result, message(TEXT))  # an earlier try's commit, met
        assert decisions_in(store) == kept
        changed = replace(result, latency_ms=result.latency_ms + 1)
        with pytest.raises((sqlite3.IntegrityError, psycopg.errors.UniqueViolation)):
            store.record(changed, message(TEXT))
        assert decisions_in(store) == kept and store.verify()["ok"] is True


def test_a_try_that_meets_its_own_decision_and_cannot_read_it_back_raises_the_refusal(
    db_target: str, base: DecisionResult, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read back that would tell a try which met its own decision whether the stored record
    is its own stays busy past its time: that is not to be told, so the unique key's refusal is
    raised as it is. Never `StoreBusy`, which a decision's record takes for nothing kept
    (`Decision._record` tries again, then answers `DecisionUnrecorded`, a 503 that says the
    decision is kept nowhere, and the caller decides it again)."""
    with AuditStore(db_target) as store:
        result = shaped(base, Shape(seed=24), 0)
        store.record(result, message(TEXT))
        kept = decisions_in(store)
        backend = type(store._db)
        session = backend.session
        locked: list[str] = []  # the exclusive sessions opened, by their fail point

        def busy_once_locked(self: Any, *, exclusive: bool, **given: Any) -> Any:
            if locked and not exclusive:  # after the write: the read back
                raise StoreBusy("connection", "no reader is to be had")
            return session(self, exclusive=exclusive, **given)

        with monkeypatch.context() as patched:
            patched.setattr(backend, "session", busy_once_locked)
            patched.setattr(db_module, "READ_BACK_S", 0.3)
            with (
                failpoints.install({"db.session.open": exclusive_sessions(locked)}),
                pytest.raises((sqlite3.IntegrityError, psycopg.errors.UniqueViolation)),
            ):
                store.record(result, message(TEXT))
        assert locked and decisions_in(store) == kept


def test_a_unique_key_s_refusal_of_another_table_s_row_is_not_read_back(
    db_target: str, base: DecisionResult, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a refusal of the decision's own row (`decisions`) can mean an earlier try kept it:
    one of another table's (here two notes given one id) is raised at once, and nothing is read
    back. Nothing is kept."""
    looked: list[str] = []

    def recorded_already(self: Any, prepared: Any) -> bool:
        looked.append(prepared.id)
        return False

    monkeypatch.setattr(_decisions._Decisions, "_recorded_already", recorded_already)
    with AuditStore(db_target) as store:
        before = decisions_in(store)
        result = shaped(base, Shape(texts=2, seed=25), 0)
        one = uuid.UUID(int=25, version=4)
        with monkeypatch.context() as patched:
            patched.setattr(ids, "uuid4", lambda: one)
            with pytest.raises((sqlite3.IntegrityError, psycopg.errors.UniqueViolation)) as raised:
                store.record(result, message(TEXT))
        assert "notes" in str(raised.value)
        assert looked == [] and decisions_in(store) == before


def test_nothing_is_made_canonical_under_the_chain_s_lock(
    db_target: str, base: DecisionResult, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0033, point 2: each event's canonical payload, the input hash key's epoch's too, is
    made before the chain's lock (`_prepared`, `_marking`); under it (`_write`) the events are
    only hashed after the head, and no JSON is made while every other writer waits."""
    under: list[bool] = []
    made_under: list[str] = []
    canonical = _base.canonical

    def counted(value: Any) -> str:
        text = canonical(value)
        if under:
            made_under.append(text)
        return text

    write = _decisions._Decisions._write

    def locked(self: Any, db: Any, prepared: Any, **given: Any) -> Any:
        under.append(True)
        try:
            return write(self, db, prepared, **given)
        finally:
            under.clear()

    monkeypatch.setattr(_base, "canonical", counted)
    monkeypatch.setattr(_decisions._Decisions, "_write", locked)
    with AuditStore(db_target, phi=MODES["off, keyed"]) as store:
        store._hash_epoch = None  # as a process that has not seen the key's epoch
        result = shaped(base, Shape(texts=2, actions=("held", "free"), seed=26), 0)
        before = decisions_in(store)
        store.record(result, message(TEXT))
        # The epoch's event and the decision's five, chained.
        assert decisions_in(store) == (before[0] + 1, before[1] + 6)
        assert store.verify()["ok"] is True
    assert made_under == []


class Raised(Exception):
    """What a test's block raises after its session committed."""


def test_nothing_runs_on_a_session_after_its_commit_with_and_nothing_after_takes_it_back(
    db_target: str,
) -> None:
    """`commit_with` ends the session's transaction on either database (`Session.commit_with`):
    a statement after it is refused (on Postgres it would run on the connection alone, outside
    the transaction and the chain's lock, and be kept whatever followed; on SQLite it would
    join a transaction still open, which a raise would roll back), and what the block raises
    after it takes the write back on neither."""

    def setting(name: str) -> Insert:
        return Insert("settings", ("name", "value"), ((name, "1"),))

    with AuditStore(db_target) as store:
        with pytest.raises(Raised), store._db.session(exclusive=True) as db:
            db.commit_with([setting("after_commit_with_a")], "")
            with pytest.raises(RuntimeError, match="nothing more runs on it"):
                db.all(
                    "INSERT INTO settings (name, value) VALUES (?, ?)", ("after_commit_with_b", "1")
                )
            with pytest.raises(RuntimeError, match="nothing more runs on it"):
                db.commit_with([setting("after_commit_with_c")], "")
            raise Raised
        with store._db.session(exclusive=False) as db:
            kept = db.all("SELECT name FROM settings WHERE name LIKE ?", ("after_commit_with_%",))
    assert [row["name"] for row in kept] == ["after_commit_with_a"]


# -- the look-up, on Postgres ----------------------------------------------------------------


@pytest.fixture
def pg_url() -> Iterator[str]:
    """An empty Postgres schema (skipped without one)."""
    with postgres_target() as url:
        yield url


def status_of(url: str, xid: str) -> str | None:
    with psycopg.connect(url, autocommit=True) as connection:
        found = connection.execute("SELECT pg_xact_status(%s::xid8)", (xid,)).fetchone()
    return None if found is None else found[0]


def cut(*, completed: bool, url: str, pids: list[int] | None = None) -> failpoints.Action:
    """The action at `db.commit.sent` that cuts the round trip carrying the write and its
    `COMMIT`, as the watchdog or a network does: once the server has committed it
    (`completed`), or at once. The backend's id is kept in `pids`."""

    def action(name: str, context: Mapping[str, Any]) -> None:
        session = context["session"]
        opened = session.opened or {}
        if pids is not None:
            pids.append(int(opened["pid"]))
        if completed:
            waited_until = time.monotonic() + 10
            while status_of(url, str(opened["xid"])) != "committed":
                assert time.monotonic() < waited_until, "the server did not complete the write"
                time.sleep(0.005)
        db_module._shut(session.connection)

    return action


def exclusive_sessions(counted: list[str]) -> failpoints.Action:
    def action(name: str, context: Mapping[str, Any]) -> None:
        if context.get("lock"):
            counted.append(name)

    return action


def test_a_cut_of_the_first_round_trip_keeps_nothing_and_the_next_try_records(
    pg_url: str, base: DecisionResult, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The round trip that takes the lock and reads is cut (its client bound run out while
    another holds the lock): nothing written was sent, so it is `StoreBusy`, as before, and
    nothing is kept. The next try records the decision."""
    result = shaped(base, Shape(texts=1, seed=6), 0)
    with AuditStore(pg_url) as store, psycopg.connect(POSTGRES_URL, autocommit=True) as holder:
        lock_key = store._db.lock_key  # type: ignore[attr-defined]
        before = decisions_in(store)
        holder.execute("SELECT pg_advisory_lock(%s)", (lock_key,))
        try:
            with monkeypatch.context() as patched:
                patched.setattr(db_module, "_opening_s", lambda bounds, *, long, left: 0.5)
                with pytest.raises(StoreBusy):
                    store.record(result, message(TEXT))
        finally:
            holder.execute("SELECT pg_advisory_unlock(%s)", (lock_key,))
        assert decisions_in(store) == before
        store.record(result, message(TEXT))
        assert decisions_in(store) == (before[0] + 1, before[1] + 2)
        assert store.verify()["ok"] is True


def test_a_cut_after_the_write_was_sent_is_answered_as_recorded_on_the_first_try(
    pg_url: str, base: DecisionResult
) -> None:
    """Cut once sent, after the server committed it: the record looks it up by its
    transaction's id and is answered as recorded, in the one exclusive session it opened."""
    result = shaped(base, Shape(texts=2, actions=("free",), seed=7), 0)
    opened: list[str] = []
    with AuditStore(pg_url) as store:
        before = decisions_in(store)
        with failpoints.install(
            {
                "db.commit.sent": cut(completed=True, url=pg_url),
                "db.session.open": exclusive_sessions(opened),
            }
        ):
            store.record(result, message(TEXT))
        assert opened == ["db.session.open"]
        assert decisions_in(store) == (before[0] + 1, before[1] + 4)
        assert store.verify()["ok"] is True
        kept = store.get(result.id)
        assert kept is not None and kept["outcome"] == result.outcome.value


@contextmanager
def a_slow_commit(url: str, pids: list[int]) -> Iterator[None]:
    """A decision's `COMMIT` takes 3 s (a deferred trigger that sleeps), so a cut sent at once
    finds its transaction in progress. Whatever backend is still in it at the end is ended."""
    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute(
            "CREATE FUNCTION slow_commit() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN PERFORM pg_sleep(3); RETURN NULL; END $$"
        )
        connection.execute(
            "CREATE CONSTRAINT TRIGGER slow_commit AFTER INSERT ON decisions "
            "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION slow_commit()"
        )
    try:
        yield
    finally:
        with psycopg.connect(url, autocommit=True) as connection:
            for pid in pids:
                connection.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))
            connection.execute("DROP TRIGGER slow_commit ON decisions")
            connection.execute("DROP FUNCTION slow_commit()")


def cut_while_committing(url: str, store: AuditStore, result: DecisionResult) -> Any:
    """The write's `COMMIT` slowed and its round trip cut at once: what the record raised (None:
    it answered), and whether the decision was in the store as it answered."""
    pids: list[int] = []
    with a_slow_commit(url, pids):
        raised: BaseException | None = None
        with failpoints.install({"db.commit.sent": cut(completed=False, url=url, pids=pids)}):
            try:
                store.record(result, message(TEXT))
            except Exception as error:
                raised = error
        return raised, store.get(result.id) is not None


def test_a_cut_whose_backend_the_look_up_ends_keeps_nothing_and_the_next_try_records(
    pg_url: str, base: DecisionResult
) -> None:
    """Cut while its `COMMIT` is still running: the look-up finds it in progress, ends its
    backend (only while that backend holds this transaction), reads it aborted, and answers
    `StoreBusy`: nothing was kept, and the next try records the decision."""
    result = shaped(base, Shape(actions=("held",), seed=8), 0)
    with AuditStore(pg_url) as store:
        before = decisions_in(store)
        raised, kept = cut_while_committing(pg_url, store, result)
        assert isinstance(raised, StoreBusy) and not kept
        assert decisions_in(store) == before
        store.record(result, message(TEXT))
        assert decisions_in(store) == (before[0] + 1, before[1] + 2)
        assert store.verify()["ok"] is True


def test_a_cut_taken_as_kept_without_the_look_up_is_caught(
    pg_url: str, base: DecisionResult, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Planted fault PF-7 (`tests/sim/planted.py`): the cut answered as recorded without the
    look-up. In the case above it answers a decision the store does not hold."""
    WRITE_FAULTS["PF-7"](monkeypatch)
    result = shaped(base, Shape(seed=9), 0)
    with AuditStore(pg_url) as store:
        raised, kept = cut_while_committing(pg_url, store, result)
    assert raised is None and not kept  # answered as recorded, and not in the store


@pytest.mark.parametrize(
    "refusal",
    [
        lambda: psycopg.OperationalError("no reader is to be had"),
        lambda: StoreBusy("connection", "no reader is to be had"),
    ],
    ids=["the driver's error", "a busy store"],
)
def test_a_look_up_that_cannot_run_is_the_driver_s_error(
    pg_url: str,
    base: DecisionResult,
    monkeypatch: pytest.MonkeyPatch,
    refusal: Callable[[], Exception],
) -> None:
    """No reader to look the cut write up on, by the driver's refusal or a busy store's:
    whether it committed is not to be told, so the record raises the driver's error, as a cut
    `COMMIT` always did (ADR-0029), and never `Unavailable`, which would say that nothing was
    kept (`tests/test_unavailable.py`, `BOUNDARIES`). The server completed it: the decision is
    kept."""
    result = shaped(base, Shape(seed=10), 0)
    with AuditStore(pg_url) as store:
        before = decisions_in(store)
        session = PostgresBackend.session
        sent: list[int] = []

        def no_reader(self: PostgresBackend, *, exclusive: bool, **given: Any) -> Any:
            if sent and not exclusive:  # once the write was sent: the look-up's reader
                raise refusal()
            return session(self, exclusive=exclusive, **given)

        with monkeypatch.context() as patched:
            patched.setattr(PostgresBackend, "session", no_reader)
            patched.setattr(db_module, "READ_BACK_S", 0.3)  # a busy reader's tries, shortened
            with (
                failpoints.install({"db.commit.sent": cut(completed=True, url=pg_url, pids=sent)}),
                pytest.raises(psycopg.OperationalError) as raised,
            ):
                store.record(result, message(TEXT))
        assert sent  # the write was sent, and cut
        assert "no reader" not in str(raised.value)  # the cut's own error, not the reader's
        assert decisions_in(store) == (before[0] + 1, before[1] + 1)
        assert store.verify()["ok"] is True


def test_a_write_the_driver_refuses_before_sending_it_is_that_error_and_nothing_is_looked_up(
    pg_url: str, base: DecisionResult, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A value the driver cannot send (a slip of the code's own) is refused before anything of
    the write leaves: nothing can have committed, so nothing is looked up (the look-up would end
    the session's own backend and answer busy, tried again for nothing), and the error is the
    driver's, at once. Nothing is kept."""
    result = shaped(base, Shape(seed=13), 0)
    looked: list[str] = []

    def outcome(backend: PostgresBackend, xid: str, pid: int) -> None:
        looked.append(xid)

    params = Insert.params

    def unsendable(insert: Insert) -> list[Any]:
        values = params(insert)
        return [object(), *values[1:]] if insert.table == "audit_events" else values

    with AuditStore(pg_url) as store:
        before = decisions_in(store)
        with monkeypatch.context() as patched:
            patched.setattr(PostgresBackend, "outcome", outcome)
            patched.setattr(Insert, "params", unsendable)
            with pytest.raises(psycopg.ProgrammingError):
                store.record(result, message(TEXT))
        assert looked == []
        assert decisions_in(store) == before
        store.record(result, message(TEXT))  # the same decision, sent whole
        assert decisions_in(store) == (before[0] + 1, before[1] + 1)


@pytest.mark.parametrize(
    ("error", "is_cut"),
    [
        (psycopg.OperationalError("server closed the connection unexpectedly"), True),
        (psycopg.errors.ConnectionFailure(), True),
        (psycopg.errors.AdminShutdown(), True),
        (psycopg.errors.CrashShutdown(), True),
        (psycopg.errors.CannotConnectNow(), True),
        (psycopg.errors.QueryCanceled(), False),
        (psycopg.errors.PipelineAborted("pipeline aborted"), False),
        (psycopg.errors.UniqueViolation(), False),
        (psycopg.ProgrammingError("cannot adapt type 'object'"), False),
        (psycopg.DataError("PostgreSQL text fields cannot contain NUL (0x00) bytes"), False),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else str(value),
)
def test_only_a_driver_s_error_with_no_answer_read_is_a_cut(
    error: psycopg.Error, is_cut: bool
) -> None:
    """What a write sent with `COMMIT` looks up (ADR-0033, point 3): a connection lost or
    refused (class 08), a server or backend ended (57P01 to 57P03), the client's own loss of the
    connection (no SQLSTATE). Never a refusal the server answered (a statement cancelled by its
    bound, a pipeline aborted by an earlier statement's refusal, a unique index's), nor an error
    of the client's own before it sent anything (a value it cannot adapt). A connection found
    closed is a case of its own (below)."""
    assert db_module._unanswered(error) is is_cut


def test_a_connection_found_closed_sends_nothing_and_looks_nothing_up(
    pg_url: str, base: DecisionResult, monkeypatch: pytest.MonkeyPatch
) -> None:
    """psycopg says a connection is closed with an `OperationalError` and no SQLSTATE ("the
    connection is closed"), as it says the client lost one: no reading of the error tells the
    two apart (`_unanswered`). So `commit_with` asks before it sends: a write whose connection
    is closed by then sends nothing, is `StoreBusy` with nothing looked up and nothing kept,
    and the next try records the decision."""
    with psycopg.connect(pg_url) as closed:
        pass
    with pytest.raises(psycopg.OperationalError) as raised:
        closed.execute("SELECT 1")
    assert raised.value.sqlstate is None and "closed" in str(raised.value)
    assert db_module._unanswered(raised.value)  # read as a cut would be
    looked: list[str] = []

    def outcome(backend: PostgresBackend, xid: str, pid: int) -> None:
        looked.append(xid)

    commit_with = PostgresSession.commit_with
    closing = [True]

    def closed_first(self: PostgresSession, inserts: Any, returning: str) -> Any:
        if closing:  # lost since the lock's answer, before the write is sent
            closing.clear()
            self.connection.close()
        return commit_with(self, inserts, returning)

    result = shaped(base, Shape(seed=14), 0)
    with AuditStore(pg_url) as store:
        before = decisions_in(store)
        with monkeypatch.context() as patched:
            patched.setattr(PostgresBackend, "outcome", outcome)
            patched.setattr(PostgresSession, "commit_with", closed_first)
            with pytest.raises(StoreBusy):
                store.record(result, message(TEXT))
            assert looked == [] and decisions_in(store) == before
            store.record(result, message(TEXT))
        assert decisions_in(store) == (before[0] + 1, before[1] + 1)
        assert store.verify()["ok"] is True


def test_at_db_commit_sent_a_write_larger_than_a_socket_takes_has_left_whole(
    pg_url: str,
) -> None:
    """`db.commit.sent` is reached once the write and its `COMMIT` have left in full: the
    server commits a write of 8 MiB while the fail point holds, as it does a small one. psycopg
    sends a pipeline's commands only as far as the socket takes them at once, and the rest left
    with the pipeline's end, after the fail point: a cut there of a large write cut a `COMMIT`
    that had never left, not the case the fail point names."""
    statuses: list[str | None] = []

    def committed_by_now(name: str, context: Mapping[str, Any]) -> None:
        xid = str(context["session"].opened["xid"])
        until = time.monotonic() + 10
        while (status := status_of(pg_url, xid)) != "committed" and time.monotonic() < until:
            time.sleep(0.01)
        statuses.append(status)

    large = "x" * (8 << 20)
    with AuditStore(pg_url) as store:
        with (
            failpoints.install({"db.commit.sent": committed_by_now}),
            store._db.session(exclusive=True, reads="SELECT 1 AS one") as db,
        ):
            db.commit_with([Insert("settings", ("name", "value"), (("large", large),))], "")
        with store._db.session(exclusive=False) as db:
            found = db.one("SELECT length(value) AS n FROM settings WHERE name = 'large'")
    # Past `LOCK_WRITE_BYTES` on purpose, and counted as such (`_bytes_held`): forgiven here.
    assert sum(BYTES_OVER.values()) == 1
    BYTES_OVER.clear()
    assert statuses == ["committed"]
    assert found is not None and found["n"] == len(large)


@pytest.fixture
def pooled_url() -> Iterator[str]:
    """An empty database of its own, served through the pooler: no pooler keeps the startup
    option a schema needs (`tests/test_round_trips.py`, which serves the same way). Skipped
    without `MENDARI_TEST_POOLER_URL`."""
    if not (POSTGRES_URL and POOLER_URL):
        pytest.skip("set MENDARI_TEST_POOLER_URL to run through a pooler (PgBouncer)")
    name = f"record_write_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(POSTGRES_URL, autocommit=True) as connection:
        # One at a time: two CREATE DATABASE at once can each find the template in use.
        connection.execute("SELECT pg_advisory_lock(%s)", (_WORKER_DB_LOCK,))
        try:
            connection.execute(f'CREATE DATABASE "{name}"')
        finally:
            connection.execute("SELECT pg_advisory_unlock(%s)", (_WORKER_DB_LOCK,))
    try:
        yield re.sub(r"/[^/?]+(\?|$)", f"/{name}\\1", POOLER_URL, count=1)
    finally:
        with psycopg.connect(POSTGRES_URL, autocommit=True) as connection:
            connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_through_a_pooler_a_cut_write_is_looked_up_as_it_is_straight(
    pooled_url: str, base: DecisionResult
) -> None:
    """Through PgBouncer in transaction mode (ADR-0033, point 2, E3's trial), the transaction's
    id and backend are the server's: a cut once the server committed is answered as recorded on
    the first try, in one exclusive session; a cut while its `COMMIT` runs has that backend
    ended and is `StoreBusy`, nothing kept, and the next try records it."""
    done = shaped(base, Shape(texts=2, actions=("free",), seed=11), 0)
    ended = shaped(base, Shape(actions=("held",), seed=12), 0)
    opened: list[str] = []
    with AuditStore(pooled_url) as store:
        before = decisions_in(store)
        with failpoints.install(
            {
                "db.commit.sent": cut(completed=True, url=pooled_url),
                "db.session.open": exclusive_sessions(opened),
            }
        ):
            store.record(done, message(TEXT))
        assert opened == ["db.session.open"]
        assert decisions_in(store) == (before[0] + 1, before[1] + 4)
        raised, kept = cut_while_committing(pooled_url, store, ended)
        assert isinstance(raised, StoreBusy) and not kept
        assert decisions_in(store) == (before[0] + 1, before[1] + 4)
        store.record(ended, message(TEXT))
        assert decisions_in(store) == (before[0] + 2, before[1] + 6)
        assert store.verify()["ok"] is True


# -- the kept head ---------------------------------------------------------------------------


def test_the_kept_head_is_the_table_s_head_after_every_append(
    db_target: str, base: DecisionResult, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A session reads a chain's head once and keeps what it appended (`keep_head`): after each
    append, by table, the kept head and its time are those of the row it appended, which is the
    table's last. Checked on a reader once each call is done, so that the test runs nothing in
    the product's session, where each statement would count against its site under the chain's
    lock (`tests/lock_ratchet.py`): the heads a call kept for a table, in the order kept, are
    that table's last rows in `seq` order."""
    kept: list[tuple[str, str, str]] = []  # (table, head, its time), since the last check
    checked: list[str] = []

    def keeping_too(keep: Callable[..., None]) -> Callable[..., None]:
        def keep_and_say(db: Any, table: str, head: str, created_at: str) -> None:
            keep(db, table, head, created_at)
            kept.append((table, head, created_at))

        return keep_and_say

    def as_kept(store: AuditStore | hub_registry.RegistryStore) -> None:
        with store._db.session(exclusive=False) as reader:
            for table in dict.fromkeys(table for table, _, _ in kept):
                heads = [(head, at) for name, head, at in kept if name == table]
                last = reader.all(
                    f"SELECT hash, created_at FROM {table} ORDER BY seq DESC LIMIT ?",
                    (len(heads),),
                )
                assert [(row["hash"], row["created_at"]) for row in reversed(last)] == heads
                checked.extend([table] * len(heads))
        kept.clear()

    for module in (_chain, _decisions, hub_registry):
        monkeypatch.setattr(module, "keep_head", keeping_too(module.keep_head))
    with AuditStore(db_target, phi=MODES["encrypt"]) as store:
        for n, outcome in enumerate((Outcome.HUMAN_REVIEW, Outcome.AUTO, Outcome.ABSTAIN)):
            shape = Shape(outcome=outcome, texts=2, actions=("held", "free"), seed=20 + n)
            store.record(shaped(base, shape, n), message(TEXT))
            as_kept(store)
        pending = shaped(base, Shape(outcome=Outcome.HUMAN_REVIEW, texts=1, seed=30), 0)
        store.record(pending, message(TEXT))
        as_kept(store)
        assert pending.recommendation is not None
        store.resolve_review(
            pending.id,
            final_label=pending.recommendation,
            reviewer="u-1",
            texts={"text_0": "release"},
        )
        as_kept(store)
        store.record_feedback(pending.id, rating="up", reporter="u-1")
        as_kept(store)
        assert store.verify()["ok"] is True
    kind = "postgres" if db_target.startswith("postgres") else "sqlite"
    with a_target(kind, tmp_path) as hub_target:
        registry = hub_registry.RegistryStore(hub_target)
        try:
            registry.create_namespace("acme", "community", "Acme")
            as_kept(registry)
            registry.create_namespace("zenith", "community", "Zenith")
            as_kept(registry)
        finally:
            registry.close()
    assert checked.count("audit_events") >= 7 and checked.count("hub_events") >= 2


def test_no_savepoint_is_made_in_the_package() -> None:
    """A kept head is its transaction's only while no part of a transaction is rolled back on
    its own: nothing in `src/` makes a savepoint, in SQL or through the driver's nested
    `transaction()`."""
    found = []
    for path in sorted((ROOT / "src" / "mendari").rglob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                said = " ".join(node.value.upper().split())
                if any(said.startswith(word) or f"; {word}" in said for word in SAVEPOINTS):
                    found.append(f"{path.name}:{node.lineno}")
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "transaction"
            ):
                found.append(f"{path.name}:{node.lineno}")
    assert found == []


# -- the writer pin ---------------------------------------------------------------------------


def test_the_writer_pin_reads_a_postgres_record_as_a_sqlite_one(
    base: DecisionResult, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pin reads a record from the rows its write takes (`tests/support/writer_pin.py`,
    `Session.commit_with`): the same decision, written on each database, sends the same tables,
    columns, rows, kinds and payload keys."""
    if not POSTGRES_URL:
        pytest.skip("set MENDARI_TEST_DATABASE_URL to run the Postgres backend tests")
    sent: dict[str, list[Insert]] = {"sqlite": [], "postgres": []}

    def kept_by(kind: str, session: Any) -> None:
        commit_with = session.commit_with

        def taken(self: Any, inserts: Any, returning: str) -> Any:
            sent[kind].extend(inserts)
            return commit_with(self, inserts, returning)

        monkeypatch.setattr(session, "commit_with", taken)

    kept_by("sqlite", SqliteSession)
    kept_by("postgres", PostgresSession)
    shape = Shape(mode="encrypt", texts=2, actions=("held", "undeclared"), linked=True, seed=12)
    for kind in BACKENDS:
        with (
            a_target(kind, tmp_path) as target,
            pinned(shape.seed),
            AuditStore(target, phi=MODES["encrypt"]) as store,
        ):
            store.record(shaped(base, shape, 0), message(TEXT))

    def read(inserts: list[Insert]) -> list[Any]:
        return [
            (
                insert.table,
                insert.columns,
                len(insert.rows),
                [
                    (row[1], sorted(keys_of(json.loads(row[2]))))
                    for row in insert.rows
                    if insert.table == "audit_events"
                ],
            )
            for insert in inserts
        ]

    assert read(sent["sqlite"]) == read(sent["postgres"]) != []
    *_, (table, _, _, events) = read(sent["postgres"])
    assert table == "audit_events"  # the chained rows last, in one insert, in chain order
    assert [kind for kind, _ in events] == [
        "input_hash.epoch",
        "decision.created",
        *["output.held"] * 2,
        *["action.proposed"] * 2,
    ]
