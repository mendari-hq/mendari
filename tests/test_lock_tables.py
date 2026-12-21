# SPDX-License-Identifier: Apache-2.0
"""Invariant W's inventory (notes/plans/e3-completion.md, section 2.7): once the chain's lock is
granted, no statement of the session waits for a lock that a session without the chain's lock
holds. So every table the package writes both under the lock and outside it is listed here with
how W holds for it, or as a known violation with the batch of the plan that removes it.

The inventory is read from the source (`tests/support/lock_tables.py`, with `ast`), never from a
run, which reaches only the branches its tests take: `WrittenStore.create_round` writes
`usage_ledger` under the lock only for a round whose judge made calls, which until batch 5's
scenario (`tests/test_store_rows.py`) no test's round did, so the lock's ratchet never saw that
write and this inventory listed it all the same. A write whose table the source does not spell
fails until it is named in `BUILT_AT_RUN_TIME`, and a table written both ways that is not listed
fails, as does a listed one that no longer is. What a run saw under the lock
(`tests/baselines/lock_shapes.json`) is a part of what this inventory reads, site by site."""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path

import pytest

from mendari.core.agent_store import LOG_PIN
from mendari.core.audit._schema import (
    FIRST_ADMIN,
    HASH_EPOCH,
    KNOWN,
    LOG_ALIVE,
    LOG_ORIGIN,
    LOG_ROOT,
    MONITOR_REPORTED,
    PROTECTED,
    RETIRED,
    ROTATION_TARGET,
)
from mendari.core.log import ENGINE, REGISTRY
from mendari.core.recovery.records import ENROLMENT, REFUSED, WITHHELD
from tests.conftest import ROOT
from tests.support.lock_tables import LOCKED, OUTSIDE, Inventory, read_package

PACKAGE = ROOT / "src" / "mendari"
SHAPES = ROOT / "tests" / "baselines" / "lock_shapes.json"
CREATE_ROUND = "mendari.core.written:WrittenStore.create_round"

# How W holds for a table written both under the chain's lock and outside it (section 2.7):
# (a) its rows under the lock are rows no session outside it writes; (b) the opening locks them
# `FOR UPDATE NOWAIT`; (c) the write no longer touches it; (d) every write of it outside the lock
# is sent with its `COMMIT` in one round trip. Or `known`: W does not hold today, and the batch
# named removes it.
HOW = ("a", "b", "c", "d", "known")
_LOG_BOTH_WAYS = (
    "the log's rows are written outside the lock by an integrator's turn (`Integrator._tried`), "
    "which on Postgres holds the log's own lock (`pg_try_advisory_xact_lock`) from its opening to "
    "its COMMIT; under the lock only `mendari log reopen` (`_Log.reopen_log`) deletes them, and "
    "its opening tries that lock and is refused while a turn holds it, never waiting for it (on "
    "SQLite one writer at a time, and the turn's guard drops what it built)"
)
BOTH_WAYS: dict[str, tuple[str, str, str]] = {
    # table: (how, the batch that makes it hold, why)
    "usage_ledger": (
        "d",
        "3",
        "a decision's record, `save_report`, `create_round` and `JobStore._finish` upsert "
        "their usage under the lock; `add_usage` upserts the same row (today, an organization, "
        "a provider type, a purpose) outside it, on a counter's session whose upsert is sent "
        "with its COMMIT in one round trip (D3), and so does `JobStore._keep`'s unchained "
        "transaction with its slice (batch 3b): no client holds the row, and a write under the "
        "lock waits at most for the server's statements in flight on it",
    ),
    "store_files": (
        "d",
        "3",
        "a version's files are kept before the chain's lock (`_keep_files`, an unchained "
        "insert sent with its COMMIT in one round trip, section 2.6); `purge` deletes the files "
        "no version needs under it, and waits at most for such a statement",
    ),
    "hub_archives": (
        "d",
        "3",
        "a publish keeps its archive before the registry's lock (`_keep_archive`, an unchained "
        "insert sent with its COMMIT in one round trip, section 2.6); `publish` (a refused "
        "publish's archive), `delete` and `purge_archives` delete under it, and wait at most "
        "for such a statement",
    ),
    "users": (
        "a",
        "4",
        "under the lock a person's row is only ever inserted, a first record "
        "(`record_user`'s, an invitation's acceptance, a request to join, the first "
        "administrator's), and outside it a sign-in keeps a recorded row current "
        "(`_kept_current`): a row a sign-in holds is one the lock's writes never touch, and a "
        "first record raced by another's is kept current outside the lock as well",
    ),
    "oauth_tokens": (
        "b",
        "4",
        "`issue_token` deletes expired tokens and inserts one outside the lock. Retention "
        "also deletes expired tokens outside the lock, a page at a time, locked past held rows. "
        "`replace_client_keys` and `revoke_client` lock the client's tokens `FOR UPDATE NOWAIT` "
        "in their opening and delete them by key in their one write: a token an issue holds "
        "(its purge of expired ones) ends them at once (`StoreBusy`), never waited for",
    ),
    "smart_sessions": (
        "b",
        "4",
        "SMART launch and member sessions are written outside the lock (put, take, claim, "
        "replace, delete, their purge and the idle retention sweep). `end_sessions` locks a kind's "
        "rows `FOR UPDATE NOWAIT` in its opening and deletes them by key with its event: a row "
        "a sign-in holds ends it at once (`StoreBusy`), never waited for under the lock",
    ),
    "hub_idempotency": (
        "d",
        "4",
        "registry administration commits a key under the registry lock with every row "
        "and event of the operation. Outside it, the unchained key purge sends its "
        "delete with COMMIT in the same round trip",
    ),
    "idempotency_keys": (
        "d",
        "4",
        "a keyed route's one chained write takes its key's row in its own statement "
        "(`reservation`, a hold set or lifted, an action asked for) and a decision's record "
        "commits it in its guard (`Claim.guard`), as do an evaluation report and a request "
        "to join. A job step commits that guard with protected progress or the report. "
        "The claim, ordinary progress, release, failure and attachment send their own "
        "guard with COMMIT outside the lock. A version's tests use the same guard to "
        "publish protected counts under "
        "the lock. Binding the tests and publishing counts without protected inputs use "
        "one statement with COMMIT on the counters pool. Outside the lock, "
        "`bind_evaluation` commits the resolved inputs and "
        "`acknowledge` settles masked requests with the same guard. Multipart upload "
        "creation and part replacement use a reservation in the unchained write, sent "
        "with COMMIT after the upload lock. Assembly holds neither the upload lock nor the "
        "key row. The final write locks the upload and its separate internal lease NOWAIT "
        "in the opening and commits the receipt, spent marker and business rows together. "
        "The acknowledgement and `reserve`, "
        "`bind_part`, "
        "`take_over`, `release`, `partial`, `forget` (on a counter's session) and the retention "
        "job's `purge` (on the unchained pool) each send their one write, its parts' with it, "
        "with its COMMIT in one round trip (`commit_with`, as D3 does for `add_usage`), so no "
        "client holds a key's row: a write under the lock waits at most for the server's "
        "statements in flight on it",
    ),
    "idempotency_parts": (
        "d",
        "4",
        "each CDS decision advances its reserved child under the key guard in the record's "
        "one statement. Reserve, forget and purge send the children with COMMIT outside the "
        "lock. Binding an input only updates the parent on the counters pool",
    ),
    "store_jobs": (
        "b",
        "3b",
        "a job's protected claim, ordinary save, release, failure and attachment each "
        "lock the job's row in an unchained opening. Under the chain lock, `_keep` "
        "(protected progress) and `_finish` (the report) lock that row `FOR UPDATE NOWAIT` "
        "in their opening, so a "
        "row a slice holds ends it at once (`StoreBusy`), never waited for, and `create` "
        "inserts a row of a new id, which no session outside the lock holds",
    ),
    "hub_site_nonces": (
        "d",
        "6",
        "a site record's nonce is spent under the registry's lock (`accept_submission`, "
        "`request_ticket`, `withdraw_ticket`: an insert of a new key, read in the opening); the "
        "nonces past twice the clock skew are forgotten outside it after such a session "
        "committed (`_forget_nonces`, section 2.5): their keys read in its opening, which locks "
        "none, then each deleted by its key in one statement sent with its COMMIT in one round "
        "trip, its rows taken `FOR UPDATE SKIP LOCKED` inside that statement, so two such "
        "transactions, or 0.4.1's delete under the lock, pass over each other: a write under "
        "the lock meets a forgotten one's key only while that one statement runs, and waits at "
        "most for it, never for a stopped process",
    ),
    "log_leaves": (
        "b",
        "E5",
        _LOG_BOTH_WAYS,
    ),
    "log_tiles": (
        "b",
        "E5",
        _LOG_BOTH_WAYS,
    ),
    "log_heads": (
        "b",
        "E5",
        _LOG_BOTH_WAYS,
    ),
    "log_walked": (
        "b",
        "E5",
        _LOG_BOTH_WAYS,
    ),
    "settings": (
        "a",
        "4",
        "the marks are keyed by name, and the names written under the lock (an input hash key's "
        "epoch, a retired key, the rotation's target, the first administrator) are apart from "
        "those written outside it (the database's protection, a known key, the monitor's "
        "days): no name of one begins with a name of the other (`SETTINGS_UNDER`, "
        "`SETTINGS_OUTSIDE`), so a mark an open holds is one the lock's writes never touch",
    ),
}
# Writes whose table the source does not spell, by the function they are in: what each writes.
# Idempotency keys (ADR-0037): written outside the chain's lock (`OUTSIDE_KEYS`), but for a
# route's in-write one (`RESERVATION`). Each store's own: the engine's, or the registry's.
KEYS = ("idempotency_keys", "hub_idempotency")
PARTS = ("idempotency_parts", "hub_idempotency_parts")
_IDEMPOTENCY = "mendari.core.idempotency:IdempotencyKeys"
_KEYS_OUTSIDE = (
    "the store's idempotency keys (`idempotency_keys`, `idempotency_parts`; the registry's "
    "`hub_idempotency`, `hub_idempotency_parts`): one row's own write, sent with its COMMIT, "
    "outside the chain's lock (ADR-0037, section 2, point 4), on the counters' pool, or the "
    "unchained pool for the purge"
)
_PARTS_WRITTEN = "mendari.core.idempotency:_parts_written"
OUTSIDE_KEYS: dict[tuple[str, str], tuple[str, ...]] = {
    # Each a `Write` its counter's (or the purge's unchained) session sends with its COMMIT.
    (f"{_IDEMPOTENCY}._ended", "Update(keys, ...)"): KEYS,  # `release` and `partial`
    (f"{_IDEMPOTENCY}.bind_evaluation", "Update(keys, ...)"): ("idempotency_keys",),
    (f"{_IDEMPOTENCY}.forget", "Delete(keys, ...)"): KEYS,
    (f"{_IDEMPOTENCY}.forget", "Delete(parts, ...)"): PARTS,
    (f"{_IDEMPOTENCY}.purge", "Delete(keys, ...)"): KEYS,
    (f"{_IDEMPOTENCY}.purge", "Delete(parts, ...)"): PARTS,
    (f"{_IDEMPOTENCY}.reserve", "Insert(keys, ...)"): KEYS,
    (f"{_IDEMPOTENCY}.take_over", "Update(keys, ...)"): KEYS,
    (_PARTS_WRITTEN, "Delete(parts, ...)"): PARTS,
    (_PARTS_WRITTEN, "Insert(parts, ...)"): PARTS,
    (_PARTS_WRITTEN, "Update(parts, ...)"): PARTS,
}
# Of those, the write under the chain's lock, with the table it writes, so that the sites that
# reach it are read as writing it there: a converted site's reservation, the guard of its one
# write (ADR-0038), on the engine or registry keys according to the owning store.
RESERVATION = (f"{_IDEMPOTENCY}.reservation", "Insert(keys, ...)")
PARENT_GUARD = ("mendari.core.idempotency:Claim._parent", "Update(keys, ...)")
_LOG_BUILT = "mendari.core.log.integrator:Integrator._built"
_LOG_TURN = "mendari.core.log.integrator:Integrator._tried"
# The same SQL builder runs on either store. Resolve every dynamic write to both
# actual table names, including the registry's metadata and the walk checkpoint.
_LOG_WRITES = {
    (_LOG_BUILT, "Insert(self._layout.settings, ...)"): (ENGINE.settings, REGISTRY.settings),
    (_LOG_BUILT, "Insert(self._layout.leaves, ...)"): (ENGINE.leaves, REGISTRY.leaves),
    (_LOG_BUILT, "Insert(self._layout.heads, ...)"): (ENGINE.heads, REGISTRY.heads),
    (_LOG_BUILT, "Insert(self._layout.tiles, ...)"): (ENGINE.tiles, REGISTRY.tiles),
    ("mendari.core.log.walked:written", "Insert(walk.layout.walked, ...)"): (
        ENGINE.walked,
        REGISTRY.walked,
    ),
}
BUILT_AT_RUN_TIME: dict[tuple[str, str], str] = {
    **dict.fromkeys(_LOG_WRITES, "an engine or registry integrator's unchained log write"),
    ("mendari.core.db:Backend.select", "a statement: read.sql"): (
        "nothing. _single_read accepts only plain SELECTs without row locks"
    ),
    (f"{_IDEMPOTENCY}._read", "a statement: read.sql"): (
        "nothing. _lookup_read joins a request key to its ordered parts"
    ),
    ("mendari.core.log.heads:newest_head", "a statement: NEWEST_HEAD"): (
        "nothing: ENGINE.newest selects the most recent signed engine head"
    ),
    ("mendari.core.log.receipts:Receipts.find", "a statement: NEWEST_HEAD"): (
        "nothing: ENGINE.newest selects the head covering a decision"
    ),
    ("mendari.core.log.integrator:Integrator._resting", "a statement: self._idle_read"): (
        "nothing: SELECT the last event, leaf and head of the selected store"
    ),
    **dict.fromkeys(OUTSIDE_KEYS, _KEYS_OUTSIDE),
    RESERVATION: (
        "`idempotency_keys` or `hub_idempotency`, the key reserved by the guard of a "
        "converted site's one write (ADR-0037, ADR-0038), never written there otherwise"
    ),
    PARENT_GUARD: (
        "the engine's idempotency key. Its single parent update guards a report or a new "
        "request to join under the chain lock, or a masked acknowledgement outside it"
    ),
    ("mendari.core.audit._accounts:_Accounts.request_access", "a statement: read.sql"): (
        "nothing: a request to join's facts (`_request_reads`' SELECTs), read before the lock"
    ),
    ("mendari.core.audit._decisions:_decision", "a statement: read.sql"): (
        "nothing: a decision's row, `_decision_read`'s SELECT, run in its caller's session"
    ),
    ("mendari.core.audit._decisions:_events_of", "a statement: read.sql"): (
        "nothing: decisions' events, `_events_read`'s SELECT, run in its caller's session"
    ),
    ("mendari.core.audit._decisions:_page", "a statement: sql"): (
        "nothing: a page of the trail, a SELECT its caller composes"
    ),
    ("mendari.core.audit._decisions:_total", "a statement: sql"): (
        "nothing: the trail's count, a SELECT its caller composes"
    ),
    (
        "mendari.core.audit._log:_Log.reopen_log",
        "a statement: _OPENED.format(now=db_now(db.kind))",
    ): ("nothing: what a reopening reads first, a SELECT given the database's time now"),
    ("mendari.core.audit._schema:_refuse_unleafable", "a statement: _UNLEAFABLE[db.kind]"): (
        "nothing: the events the log could not hold, a SELECT of the database's kind, read by the "
        "migration to `mendari-engine/5`"
    ),
    ("mendari.core.agent_store:AgentStore._refuse_existing", "a statement: read.sql"): (
        "nothing: a version's digest and parent (`_existing_reads`' SELECTs), on a reader"
    ),
    ("mendari.core.agent_store:AgentStore._refuse_over_quota", "a statement: read.sql"): (
        "nothing: the day's usage (`_quota_read`'s SELECT), on a reader or its caller's session"
    ),
    ("mendari.core.agent_store:_present", "a statement: read.sql"): (
        "nothing: the files held (`_present_read`'s SELECT), run in its caller's session"
    ),
    ("mendari.hub.opening:found_in", "a call: Found"): (
        "nothing: the rows an opening's reads found, held with the session they ran in"
    ),
    ("mendari.hub.opening:Found.rows", "a statement: read.sql"): (
        "nothing: an opening's SELECTs (`Opening.read`), run in a session that is not converted "
        "(a reader's check before the lock)"
    ),
    ("mendari.hub.registry:_registry_app.<locals>.signed_report", "a call: store._unlisted"): (
        "nothing: `RegistryStore._unlisted` reads `hub_claims`, on a store the app closes over"
    ),
}
# Every write named there, with the tables it writes: read into the inventory as the source's
# own, so that a table written by a value is placed under the lock or outside it as any other.
SPELLED: dict[tuple[str, str], tuple[str, ...]] = {
    **_LOG_WRITES,
    **OUTSIDE_KEYS,
    RESERVATION: KEYS,
    PARENT_GUARD: ("idempotency_keys",),
}
# Writes a site commits that it is handed as values the reader cannot follow, by the site: the
# tables, and the call in its source that builds them.
RECORD = "mendari.core.audit._decisions:_Decisions.record"
JOBS = "mendari.evals.store_jobs:JobStore"
_JOB_GUARDS = {
    "advance": 'step.resume(running, "working")',
    "_keep": "step.progress(kept, progress)",
    "_release_step": "step.restore(original)",
    "_fail": "step.write(db, _job_steps.effects(plan, [change], used))",
    "_attach": "step.settle(answer, terminal=proof)",
    "_finish": "step.write(db, _job_steps.effects(plan, [*writes, ended]))",
}
CARRIED: dict[str, tuple[tuple[str, ...], str, str]] = {
    # a decision's key, set `committed` by the record's own list (`Claim.guard`, ADR-0037)
    RECORD: (
        ("idempotency_keys", "idempotency_parts"),
        "core/audit/_decisions.py",
        "claim.guard()",
    ),
    # Step builds a Plan before the session sends the guarded list of effects.
    **{
        f"{JOBS}.{method}": (("idempotency_keys",), "evals/store_jobs.py", _JOB_GUARDS[method])
        for method in ("_keep", "_finish")
    },
}


_ROTATION = "mendari.core.audit._rotation:_Rotation"
_REOPEN = "mendari.core.audit._log:_Log.reopen_log"
_ROTATION_PARTS = tuple(
    f"{_ROTATION}.{part}"
    for part in (
        "_apply_inputs",
        "_rotate_notes",
        "_rotate_datasets",
        "_rotate_connections",
        "_rotate_written",
    )
)
# The names `settings` is written under (W's (a) for it, batch 4), each with the sites that
# write it: under the chain's lock, and outside it.
SETTINGS_UNDER: dict[str, tuple[str, ...]] = {
    HASH_EPOCH: (
        "mendari.core.audit._decisions:_Decisions.record",
        "mendari.core.audit._review:_Review.propose_action",
    ),
    RETIRED: _ROTATION_PARTS,
    FIRST_ADMIN: ("mendari.core.audit._accounts:_Accounts.first_administrator",),
    # A new log's name, fixed by `mendari log reopen` (ADR-0039, point 12).
    LOG_ORIGIN: (_REOPEN,),
    # A round whose close a restore undid and its rules refuse again (ADR-0042).
    WITHHELD: ("mendari.core.written:WrittenStore.close_again",),
}
SETTINGS_OUTSIDE: dict[str, tuple[str, ...]] = {
    LOG_PIN: ("mendari.core.agent_store:OrgPins._compare",),
    # The rotation's target, set by `rotate_phi`'s unchained transaction (batch 3b).
    ROTATION_TARGET: (f"{_ROTATION}.rotate_phi",),
    PROTECTED: ("mendari.core.audit._base:_Base._protected",),
    KNOWN: ("mendari.core.audit._base:_Base._protected",),
    MONITOR_REPORTED: (
        "mendari.core.audit._operations:_Operations.list_monitoring",
        "mendari.core.audit._operations:_Operations.report_missed_monitoring",
    ),
    # The log's first key, with its first head (ADR-0039); its origin is the migration's.
    LOG_ROOT: ("mendari.core.log.integrator:Integrator._tried",),
    # That an engine's integrator runs, written by its runner once a minute (ADR-0039, point 12).
    LOG_ALIVE: ("mendari.core.audit._log:_Log.log_alive",),
    # The recovery journal's generation, with every writer stopped or at its renewal (ADR-0042).
    ENROLMENT: ("mendari.core.recovery.lane:ErasureLane._mark",),
    # An erasure refused while the journal's custodian did not answer, until it is told.
    REFUSED: (
        "mendari.core.recovery.lane:ErasureLane._keep_refused",
        "mendari.core.recovery.lane:ErasureLane._tell_refused",
    ),
    # An organization's binding, and what the exporter checked of the archive: both sealed, the
    # second replaced only where it is still the row the run read.
    "log.archive.": (
        "mendari.core.log.archive_checks:Memory.doubt",
        "mendari.core.log.archive_checks:Memory.remember",
        "mendari.core.log.archive_session:project",
    ),
}
# The one name written both ways: the log's first key, written down by an integrator's turn and
# deleted by `mendari log reopen` under the lock, apart by the log's own lock as the log's tables
# are (`_LOG_BOTH_WAYS`, W's (b)): each with the sites under the lock that write it.
SETTINGS_BOTH: dict[str, tuple[str, ...]] = {LOG_ROOT: (_REOPEN,)}


def written_tables(package: Path = PACKAGE) -> Inventory:
    """Every table the package writes, with the writes its source does not spell named."""
    found = read_package(package, spelled=SPELLED)
    # These guards reach the writer via a context variable. Count their
    # actual tables for the both-ways inventory as well as the shape check.
    for site, (tables, _, _) in CARRIED.items():
        for table in tables:
            found.add(table, LOCKED, site)
    for method in _JOB_GUARDS.keys() - {"_finish"}:
        found.add("idempotency_keys", OUTSIDE, f"{JOBS}.{method}")
    return found


@pytest.fixture(scope="module")
def inventory() -> Inventory:
    return written_tables()


def test_the_sites_that_commit_a_key_with_their_write_are_read_as_writing_it(
    inventory: Inventory,
) -> None:
    """A keyed route's one chained write commits its key with it (ADR-0037): the decision's
    record, a hold set or lifted, an action asked for."""
    assert SPELLED.keys() <= BUILT_AT_RUN_TIME.keys()
    for _tables, path, call in CARRIED.values():
        assert call in (PACKAGE / path).read_text(encoding="utf-8"), (path, call)
    assert set(CARRIED[RECORD][0]) == {"idempotency_keys", "idempotency_parts"}
    source = (PACKAGE / "evals/store_jobs.py").read_text(encoding="utf-8")
    for method, call in _JOB_GUARDS.items():
        body = source.split(f"    def {method}(", 1)[1].split("\n    def ", 1)[0]
        assert call in body, (method, call)
    assert ".bound_guard(refs, finished=finished)" in (PACKAGE / "evals/_job_steps.py").read_text(
        encoding="utf-8"
    )
    registry = {
        "RegistryStore": (
            "claim",
            "decide_claim",
            "set_publisher_type",
            "add_key",
            "mint_token",
            "revoke_token",
            "review",
            "recall",
            "delete",
        ),
        "SiteStore": ("register_site", "decide_site", "add_site_key", "revoke_site_key"),
    }
    for store, methods in registry.items():
        module = "registry" if store == "RegistryStore" else "sites"
        for method in methods:
            site = f"mendari.hub.{module}:{store}.{method}"
            assert site in inventory.tables["hub_idempotency"][LOCKED], site
    assert {
        "mendari.core.audit._governance:_Governance.hold_automation",
        "mendari.core.audit._governance:_Governance.lift_hold",
        "mendari.core.audit._review:_Review.propose_action",
        "mendari.core.audit._accounts:_Accounts.request_access",
        "mendari.core.agent_store:AgentStore._insert",
        "mendari.core.agent_store:AgentStore.decide_proposal",
        "mendari.core.agent_store:AgentStore.add_dataset",
        "mendari.evals.store_jobs:JobStore.create",
        f"{JOBS}._keep",
        f"{JOBS}._finish",
        "mendari.core.agent_store:AgentStore.add_key",
        "mendari.core.agent_store:AgentStore.revoke_key",
        "mendari.core.agent_store:AgentStore.promote",
        "mendari.core.agent_store:AgentStore.retire",
        "mendari.core.agent_store:AgentStore.withdraw",
        "mendari.core.audit._reports:_Reports.save_report",
        "mendari.server.store_tests:_write",
    } <= inventory.tables["idempotency_keys"][LOCKED]
    assert "mendari.server.store_tests:_write" in inventory.tables["idempotency_keys"][OUTSIDE]
    assert f"{_IDEMPOTENCY}.acknowledge" in inventory.tables["idempotency_keys"][OUTSIDE]
    assert f"{_IDEMPOTENCY}.bind_evaluation" in inventory.tables["idempotency_keys"][OUTSIDE]


def test_every_write_named_is_read_with_its_tables(inventory: Inventory) -> None:
    """A write the source does not spell is named with the tables it writes (`SPELLED`), never
    only with words: a table written by a value outside the lock and by another site under it is
    then one the both-ways check sees (it once missed `idempotency_keys`)."""
    writes = {
        named
        for named in BUILT_AT_RUN_TIME
        if named[1].startswith(("a write:", "Insert", "Update", "Delete"))
    }
    assert writes == set(SPELLED), sorted(writes ^ set(SPELLED))
    assert all(SPELLED[named] for named in SPELLED)
    for layouts in _LOG_WRITES.values():
        for table in layouts:
            assert _LOG_TURN in inventory.tables[table][OUTSIDE], table
    for named, tables in OUTSIDE_KEYS.items():
        # A reservation's parts are built by a function of the module its session calls.
        site = f"{_IDEMPOTENCY}.reserve" if named[0] == _PARTS_WRITTEN else named[0]
        for table in tables:
            assert site in inventory.tables[table][OUTSIDE], (named, table)
    assert "idempotency_keys" in inventory.both_ways()
    # The same conditional reservation now guards multipart staging outside
    # the chain and ordinary events within it. Verify the exact two upload sites.
    staged = read_package(PACKAGE, spelled={RESERVATION: SPELLED[RESERVATION]})
    internal = {
        "mendari.core.upload_lease:reserve",
        "mendari.core.upload_lease:Lease.reject",
        "mendari.core.upload_lease:Lease.release",
    }
    assert staged.tables["idempotency_keys"][OUTSIDE] == internal | {
        "mendari.core.agent_store:AgentStore.begin_upload",
        "mendari.core.agent_store:AgentStore.add_part",
    }
    assert "idempotency_keys" in staged.both_ways()
    # Without the dynamic names only the internal lease writes are visible
    # outside the chain. Every caller-key reservation should disappear.
    blind = read_package(PACKAGE, spelled={})
    assert blind.tables["idempotency_keys"][OUTSIDE] == internal
    assert f"{_IDEMPOTENCY}.reserve" not in blind.tables["idempotency_keys"][OUTSIDE]
    assert unlisted(inventory, set(BOTH_WAYS) - {"idempotency_keys"}) == ["idempotency_keys"]


def test_the_settings_names_under_the_lock_are_apart_from_those_outside_it(
    inventory: Inventory,
) -> None:
    """`settings` is written both ways, by name: W holds as (a) only while no name written
    under the lock begins with one written outside it, or the reverse, and every site that
    writes the table is one of those that write these names. A site that writes another name
    fails here until it is placed."""
    for under in SETTINGS_UNDER:
        for outside in SETTINGS_OUTSIDE:
            if outside in SETTINGS_BOTH:
                continue
            assert not under.startswith(outside) and not outside.startswith(under), (
                under,
                outside,
            )
    assert set(SETTINGS_BOTH) <= set(SETTINGS_OUTSIDE)
    assert not set(SETTINGS_BOTH) & set(SETTINGS_UNDER)
    locked = {
        site for sites in (*SETTINGS_UNDER.values(), *SETTINGS_BOTH.values()) for site in sites
    }
    apart = {site for sites in SETTINGS_OUTSIDE.values() for site in sites}
    assert set(inventory.tables["settings"][LOCKED]) == locked
    assert set(inventory.tables["settings"][OUTSIDE]) == apart


def test_every_write_resolves_to_a_table_or_is_named(inventory: Inventory) -> None:
    assert inventory.sessions > 200  # every session of the package was read
    assert set(inventory.unresolved) == set(BUILT_AT_RUN_TIME), (
        "a statement or a write whose table the source does not spell: name it in "
        f"BUILT_AT_RUN_TIME with what it writes\n{sorted(inventory.unresolved)}"
    )


def unlisted(inventory: Inventory, listed: Iterable[str]) -> list[str]:
    """The tables written both under the chain's lock and outside it that `listed` does not
    name: what the inventory fails on."""
    return sorted(inventory.both_ways() - set(listed))


def test_every_table_written_both_ways_is_listed_with_how_w_holds(inventory: Inventory) -> None:
    both = inventory.both_ways()
    missing = unlisted(inventory, BOTH_WAYS)
    assert not missing, (
        "written under the chain's lock and outside it, and not listed: say how invariant W "
        "holds for each in BOTH_WAYS (section 2.7), or make it hold\n"
        + "\n".join(
            f"{table}: under {sorted(inventory.tables[table][LOCKED])}, "
            f"outside {sorted(inventory.tables[table][OUTSIDE])}"
            for table in missing
        )
    )
    assert not set(BOTH_WAYS) - both, f"no longer written both ways: {set(BOTH_WAYS) - both}"
    for table, (how, batch, why) in BOTH_WAYS.items():
        assert how in HOW and why.strip(), table
        assert how != "known" or batch in ("3", "3b", "4", "5", "6", "7", "8"), table


def test_a_d_table_is_written_outside_the_lock_only_with_its_commit(inventory: Inventory) -> None:
    """Invariant W's (d): every write of the table outside the lock is a `Write` its session
    sends with its `COMMIT` in one round trip (`commit_with`), never a statement of its own
    (`.all`, `.one`), which a stalled client could hold uncommitted."""
    for table, (how, _, _) in BOTH_WAYS.items():
        if how == "d":
            assert not inventory.stated.get(table), (table, sorted(inventory.stated[table]))


def test_the_registry_migrations_post_ddl_insert_is_under_the_lock(inventory: Inventory) -> None:
    site = "mendari.hub.registry:_attest"
    assert site in inventory.migrations
    assert site in inventory.tables["hub_events"][LOCKED]


def test_it_lists_create_round_s_usage_from_the_source(inventory: Inventory) -> None:
    """A branch is listed whether a run reaches it or not: `create_round` writes `usage_ledger`
    under the lock only when its judge made calls (a run reaches it since batch 5's scenario)."""
    assert CREATE_ROUND in inventory.tables["usage_ledger"][LOCKED]
    assert {
        "mendari.core.audit._decisions:_Decisions.record",
        "mendari.core.audit._reports:_Reports.save_report",
        "mendari.evals.store_jobs:JobStore._finish",
    } <= inventory.tables["usage_ledger"][LOCKED]
    # A slice's usage is kept outside the lock since batch 3b, with its COMMIT.
    assert {
        "mendari.core.audit._usage:_Usage.add_usage",
        "mendari.evals.store_jobs:JobStore._keep",
    } <= inventory.tables["usage_ledger"][OUTSIDE]


def test_what_a_run_saw_written_under_the_lock_is_in_the_inventory(inventory: Inventory) -> None:
    """Every table a run saw a site write under the lock (`lock_shapes.json`) is one the source
    says the site writes there: the inventory misses no write the tests reach."""
    if not SHAPES.is_file():
        pytest.skip("no lock_shapes.json: MENDARI_LOCK_RATCHET=update writes it")
    sites = json.loads(SHAPES.read_text(encoding="utf-8"))["sites"]
    missed = []
    for site, shapes in sites.items():
        if "[open" in site:
            continue  # a store's open: its schema and its mark, not a session of the package's
        for shape in shapes:
            verb, _, tables = shape.partition(" ")
            if verb not in ("INSERT", "UPSERT", "UPDATE", "DELETE", "WRITE"):
                continue
            for table in tables.split(","):
                carried = CARRIED.get(site, ((), "", ""))[0]
                if site not in inventory.tables.get(table, {}).get(LOCKED, set()) and (
                    table not in carried
                ):
                    missed.append(f"{site}: {table}")
    assert not missed, missed


def test_an_uploads_start_and_the_days_statement_are_written_outside_the_lock_only(
    inventory: Inventory,
) -> None:
    """Batch 3c, release N+2: `begin_upload` and `record_checkpoint` leave the chain's lock (in
    0.4.1 they kept it, beside 0.4.0), so the tables they write are written outside it only:
    `store_uploads` and `store_upload_parts` leave `BOTH_WAYS`, and `checkpoint_statements`,
    written under the lock alone until then, joins none."""
    tables = ("store_uploads", "store_upload_parts", "checkpoint_statements")
    for table in tables:
        assert not inventory.tables[table].get(LOCKED), (table, inventory.tables[table])
        assert table not in BOTH_WAYS, table
    assert {
        "mendari.core.agent_store:AgentStore.begin_upload",
        "mendari.core.agent_store:AgentStore.add_part",
    } <= inventory.tables["store_uploads"][OUTSIDE] | inventory.tables["store_upload_parts"][
        OUTSIDE
    ]
    assert inventory.tables["checkpoint_statements"][OUTSIDE] == {
        "mendari.core.audit._verify:_Verification.record_checkpoint"
    }


PLANTED = {
    "planted/__init__.py": "",
    "planted/store.py": """
from planted.helpers import _bump


class Store:
    def under(self):
        with self._db.session(exclusive=True) as db:
            self._write(db)

    def _write(self, db):
        db.all("INSERT INTO audit_events (x) VALUES (?)", (1,))
        _bump(db)
        self._tally(db)

    def _tally(self, db):
        db.all("UPDATE planted_tallies SET n = n + 1")

    def outside(self):
        with self._db.session(exclusive=False, counter=True) as db:
            db.all("UPDATE planted_counts SET n = n + 1 WHERE k = ?", ("a",))

    def counted(self):
        with self._db.session(exclusive=True) as db:
            from planted.helpers import _count

            _count(db)

    def read(self):
        with self._db.snapshot() as db:
            db.all("DELETE FROM never_read_only")
""",
    "planted/helpers.py": """
SQL = "INSERT INTO planted_counts (k, n) VALUES (?, 1) " + "ON CONFLICT (k) DO UPDATE SET n = 1"


def _bump(db):
    db.all(SQL, ("a",))


def _count(db):
    db.all("INSERT INTO planted_local (n) VALUES (1)")


def _anywhere(db, table):
    with db.session(exclusive=False) as inner:
        inner.all(f"DELETE FROM {table}")
""",
    # A cycle of calls entered at both ends: `a` writes, `b` only calls it back.
    "planted/cycle.py": """
def a(db, n):
    if n:
        b(db, n - 1)
    db.all("INSERT INTO planted_cycle (n) VALUES (?)", (n,))


def b(db, n):
    a(db, n)


class Cycle:
    def first(self):
        with self._db.session(exclusive=True) as db:
            a(db, 1)

    def second(self):
        with self._db.session(exclusive=False) as db:
            b(db, 1)
""",
    # What the reader once passed over: a lambda's statement, `Insert(table=...)`, a statement
    # extended with `+=`, a session handed to a callable it cannot name, and a migration.
    "planted/more.py": """
from mendari_like import Insert, open_store, retried


def _migrate(db, found):
    db.all("UPDATE planted_backfill SET n = 0")


class More:
    def open(self):
        return open_store("x", migration=_migrate)

    def lambdas(self):
        with self._db.session(exclusive=False) as db:
            retried(lambda: db.all("UPDATE planted_lambda SET n = 1"))

    def keyword(self):
        with self._db.session(exclusive=True) as db:
            db.commit_with([Insert(table="planted_keyword", columns=("n",), rows=((1,),))])

    def extended(self):
        with self._db.session(exclusive=True) as db:
            sql = "DELETE FROM planted_extended"
            sql += " WHERE n = 1"
            db.all(sql)

    def handed(self, step):
        with self._db.session(exclusive=True) as db:
            step(db)
""",
    "planted/helper.py": """
from planted.store import Store


class Helper:
    def __init__(self, store: Store):
        self.store = store

    def outside(self):
        with self.store._db.session(exclusive=False) as db:
            self.store._tally(db)


class Loose:
    def __init__(self, store):
        self.store = store

    def either(self, exclusive):
        with self.store._db.session(exclusive=exclusive) as db:
            self.store.inner._tally(db)
""",
}


def test_a_table_written_both_ways_is_found_and_fails_unlisted(tmp_path: Path) -> None:
    """A planted package: an exclusive session that writes a table through a method and a
    function of another module (its statement a constant there), and a counter's session that
    writes it too; a function imported in the caller's body; a helper that writes a table
    through `self.store.<method>`, outside the lock, which the store writes under it; a
    snapshot's statement is no write; a table named by a value is unresolved."""
    for name, source in PLANTED.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(source, encoding="utf-8")
    planted = read_package(tmp_path / "planted", package="planted")
    assert planted.both_ways() == {"planted_counts", "planted_tallies", "planted_cycle"}
    # The check that fails the real package's inventory, run on the planted one.
    assert unlisted(planted, BOTH_WAYS) == ["planted_counts", "planted_cycle", "planted_tallies"]
    assert planted.tables["planted_counts"][LOCKED] == {"planted.store:Store.under"}
    assert planted.tables["planted_counts"][OUTSIDE] == {"planted.store:Store.outside"}
    # Written outside the lock by a statement, not with its session's COMMIT: no (d).
    assert planted.stated["planted_counts"] == {"planted.store:Store.outside"}
    assert "planted_lambda" in planted.stated and "planted_keyword" not in planted.stated
    assert planted.tables["audit_events"] == {LOCKED: {"planted.store:Store.under"}, OUTSIDE: set()}
    assert "never_read_only" not in planted.tables
    assert planted.unresolved == {
        ("planted.helpers:_anywhere", "a write: DELETE FROM {...}"),
        ("planted.more:More.extended", "a statement: sql"),
        ("planted.more:More.handed", "a call: step"),
    }
    # Through an attribute's attribute: by its class where the source says it (`store: Store`),
    # else by every method of that name; a session whose `exclusive=` is a value, both ways.
    assert planted.tables["planted_tallies"] == {
        LOCKED: {"planted.store:Store.under", "planted.helper:Loose.either"},
        OUTSIDE: {"planted.helper:Helper.outside", "planted.helper:Loose.either"},
    }
    # A function imported in the caller's own body.
    assert planted.tables["planted_local"] == {
        LOCKED: {"planted.store:Store.counted"},
        OUTSIDE: set(),
    }
    # A cycle's writes reach every member, wherever a session enters it: `second` enters at
    # `b`, which `first` reached inside the cycle while `a` was still open.
    assert planted.tables["planted_cycle"] == {
        LOCKED: {"planted.cycle:Cycle.first"},
        OUTSIDE: {"planted.cycle:Cycle.second"},
    }
    # A lambda's statement is read where it is written; `Insert(table=...)` as `Insert("t")`;
    # a migration's write is under the open's lock, by the migration's site.
    assert planted.tables["planted_lambda"] == {
        LOCKED: set(),
        OUTSIDE: {"planted.more:More.lambdas"},
    }
    assert planted.tables["planted_keyword"] == {
        LOCKED: {"planted.more:More.keyword"},
        OUTSIDE: set(),
    }
    assert planted.tables["planted_backfill"] == {
        LOCKED: {"planted.more:_migrate"},
        OUTSIDE: set(),
    }
    assert planted.migrations == {"planted.more:_migrate"}
    assert "planted_extended" not in planted.tables
