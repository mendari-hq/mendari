# SPDX-License-Identifier: Apache-2.0
"""The read-only rotation survey's answers, query work and retained values."""

from __future__ import annotations

import json
import weakref
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mendari import Agent, AuditStore, Decision
from mendari.core.audit import _rotation
from mendari.core.audit._schema import CHECK_FAILURES_SHOWN, RETIRED, ROTATE_BATCH
from mendari.core.db import SqliteSession
from mendari.core.phi import PhiPolicy, Sealed, key_id
from mendari.errors import MendariError, StoreBusy
from tests.conftest import INPUT_HASH_KEY, message
from tests.support.released import catalog, contents, downgrade
from tests.test_audit_store_rows import sealed_elsewhere
from tests.test_rotation import NEW, OLD, OTHER, keep_inputs, reviewed, ring
from tests.test_verify_complete import rows, tamper

NOW, PREVIOUS = key_id(NEW), key_id(OLD)


@pytest.mark.parametrize("version", [1, 2, 3, 4])
def test_earlier_layouts_are_surveyed_without_a_migration(
    tmp_path: Path, triage_agent: Agent, version: int
) -> None:
    path = str(tmp_path / "earlier.db")
    with AuditStore(path, phi=ring(OLD)) as store:
        reviewed(store, triage_agent, 1)
        sealed_elsewhere(store)
        opened = store.phi_check()
        assert opened["ready"]
    with AuditStore(path, phi=ring(NEW, OLD), read_only=True) as store:
        pending = store.phi_check()
        assert pending["failures"] == 11
    downgrade(path, "engine", to=version)
    before = catalog(path), contents(path)
    for policy, expected in ((ring(OLD), opened), (ring(NEW, OLD), pending)):
        with AuditStore(path, phi=policy, read_only=True) as reader:
            assert reader.phi_check(batch=1) == expected
    assert (catalog(path), contents(path)) == before


def _notes(store: AuditStore, names: Sequence[str]) -> list[dict[str, str]]:
    """Several notes for the same decision. Choose their event order independently."""
    refs = []
    with store._db.session(exclusive=True) as db:
        for name in names:
            row, ref = store._made_note("d", "feedback.recorded", "synthetic", note_id=name)
            db.all(
                "INSERT INTO notes (id, decision_id, event, org, created_at, sealed) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                row,
            )
            refs.append(ref)
    return refs


def _references(store: AuditStore, refs: Sequence[Any], subject: str = "d") -> None:
    with store._db.session(exclusive=True) as db:
        store._append_many(
            db,
            "feedback.recorded",
            [(subject, {"org": "org-a", "note_ref": ref}) for ref in refs],
        )


@pytest.mark.parametrize("batch", [1, 2, 3, 7, 500])
def test_last_reference_wins_but_notes_are_checked_once_in_id_order(
    tmp_path: Path, batch: int
) -> None:
    with AuditStore(tmp_path / "notes.db", phi=ring(NEW, OLD)) as store:
        z, a, b, c, d, plain, erased, _ = _notes(
            store, ["z", "a", "b", "c", "d", "plain", "erased", "orphan"]
        )
        tamper(store, "UPDATE notes SET sealed = NULL WHERE id='erased'")
        tamper(store, "UPDATE notes SET sealed = '{}' WHERE id='plain'")
        tamper(store, "UPDATE notes SET sealed = 'broken' WHERE id='b'")
        tamper(
            store,
            "UPDATE notes SET sealed=? WHERE id='c'",
            (store.phi.seal_note("c", "d", {"salt": "!", "text": "synthetic"}),),
        )
        tamper(
            store,
            "UPDATE notes SET sealed=?, created_at='late' WHERE id='d'",
            (ring(OLD).seal_note("d", "d", {}),),
        )
        _references(store, [z, dict(a, sha256="wrong"), b, c, d, plain, erased, None])
        tamper(store, "UPDATE audit_events SET writer=NULL")
        tamper(store, "DELETE FROM audit_events WHERE seq=8")  # a gap
        _references(store, [None, {"id": "absent"}, a, a, dict(z, sha256="wrong")], "other")
        # This check has always matched on note ID alone. It opens an unreferenced
        # note too and ignores an event without a stored note. verify(notes=True)
        # separately checks event attribution and erasure.
        checked = store.phi_check(batch=batch)
        assert checked["by_key"] == {
            "inputs": {},
            "notes": {NOW: 4, PREVIOUS: 1, "invalid": 1},
        }
        assert checked["newest_not_current"][PREVIOUS] == "late"
        assert checked["failures"] == 4 and not checked["ready"]
        assert checked["failed"] == [
            {"kind": "note", "id": name, "key": why}
            for name, why in [
                ("b", "invalid"),
                ("c", "commitment"),
                ("d", PREVIOUS),
                ("z", "commitment"),
            ]
        ]


@pytest.mark.parametrize("batch", [1, 2, 4, 500])
def test_optional_families_keep_the_first_sample_in_table_scan_order(
    tmp_path: Path, batch: int
) -> None:
    path = tmp_path / "other.db"
    with AuditStore(path, phi=ring(OLD)) as before:
        sealed_elsewhere(before)
        expected: list[dict[str, str]] = []
        for table, kind in [
            ("store_datasets", "dataset"),
            ("agent_connections", "connection"),
            ("written_items", "written"),
        ]:
            # Neither an empty id nor a non-positive rowid may be lost on page one.
            for row, name in zip(
                rows(before, f"SELECT rowid FROM {table} ORDER BY rowid"),
                ["z", "", "a"],
                strict=True,
            ):
                tamper(before, f"UPDATE {table} SET id=? WHERE rowid=?", (name, row["rowid"]))
            tamper(before, f"UPDATE {table} SET rowid=-7 WHERE id='z'")
            expected.extend(
                {"kind": kind, "id": row["id"], "key": PREVIOUS}
                for row in rows(before, f"SELECT id FROM {table} ORDER BY rowid")
            )
        tamper(before, "UPDATE agent_connections SET token_set_at='newest' WHERE id=''")
        tamper(
            before, "INSERT INTO settings (name,value) VALUES (?, 'retired')", (RETIRED + PREVIOUS,)
        )
    with AuditStore(path, phi=ring(NEW, OLD, OTHER), read_only=True) as store:
        checked = store.phi_check(batch=batch)
        assert checked == {
            "current": NOW,
            "read": sorted([PREVIOUS, key_id(OTHER)]),
            "read_not_retired": [key_id(OTHER)],
            "current_retired": False,
            "by_key": {
                "inputs": {},
                "notes": {},
                "datasets": {PREVIOUS: 3},
                "connections": {PREVIOUS: 3},
                "written": {PREVIOUS: 3},
            },
            "newest_not_current": {PREVIOUS: "newest"},
            "failures": 9,
            "failed": expected,
            "hash_epochs": {},
            "ready": False,
        }
    with AuditStore(path, phi=ring(NEW)) as store:
        tamper(store, "UPDATE store_datasets SET sealed=0")
        tamper(store, "UPDATE agent_connections SET token=NULL")
        tamper(store, "UPDATE written_items SET body=NULL WHERE id='z'")
        tamper(store, "UPDATE written_items SET sealed=0 WHERE id<>'z'")
        tamper(store, "INSERT INTO settings (name,value) VALUES (?, 'retired')", (RETIRED + NOW,))
        checked = store.phi_check(batch=batch)
        assert checked["by_key"] == {"inputs": {}, "notes": {}}
        assert checked["current_retired"] and not checked["ready"] and checked["failures"] == 0


def test_late_corrections_can_change_the_entire_sample(tmp_path: Path) -> None:
    with AuditStore(tmp_path / "late.db", phi=ring(NEW)) as store:
        names = [f"n{i:03}" for i in range(2 * CHECK_FAILURES_SHOWN + 2)]
        refs = _notes(store, names)
        tamper(store, "UPDATE notes SET rowid=-9000000000000 WHERE id=?", (names[-1],))
        tamper(store, "UPDATE notes SET rowid=9000000000000 WHERE id=?", (names[-2],))
        _references(store, [dict(ref, sha256="wrong") for ref in reversed(refs)])
        # Correct every would-be sample failure, then repeat the last mismatch.
        _references(store, [*refs[:CHECK_FAILURES_SHOWN], {"id": names[-1]}])
        checked = store.phi_check(batch=3)
        assert checked == store.phi_check(batch=1) == store.phi_check()
        assert checked["by_key"]["notes"] == {NOW: len(names)}
        assert checked["failures"] == CHECK_FAILURES_SHOWN + 2
        assert checked["failed"] == [
            {"kind": "note", "id": name, "key": "commitment"}
            for name in names[CHECK_FAILURES_SHOWN:-2]
        ]


@pytest.mark.parametrize("pooled", [False, True], ids=["direct", "pooled"])
def test_postgres_snapshot_pages_and_transaction_pool_reuse(pooled: bool) -> None:
    """Every cursor and tuple address belongs exclusively to its survey snapshot."""
    from tests.conftest import postgres_target
    from tests.test_idempotency import pooled_database

    target = pooled_database if pooled else postgres_target
    with target() as url, AuditStore(url, phi=ring(NEW, OLD)) as store:
        keep_inputs(store, 9)
        sealed_elsewhere(store)
        refs = _notes(store, [f"n{i:03}" for i in range(2 * CHECK_FAILURES_SHOWN + 3)])
        _references(store, [dict(ref, sha256="old") for ref in reversed(refs)])
        _references(store, refs[:CHECK_FAILURES_SHOWN])
        first = store.phi_check(batch=7)
        assert first["failures"] == len(refs) - CHECK_FAILURES_SHOWN
        assert first["failed"] == [
            {"kind": "note", "id": ref["id"], "key": "commitment"}
            for ref in refs[CHECK_FAILURES_SHOWN : 2 * CHECK_FAILURES_SHOWN]
        ]
        for name in ("connections", "datasets", "written"):
            assert first["by_key"][name] == {NOW: 3}
        assert first["by_key"]["inputs"] == {NOW: 13}  # nine ciphertexts and four details
        assert first["by_key"]["notes"] == {NOW: len(refs)}
        assert store.phi_check(batch=1) == first == store.phi_check(batch=500)
        _references(store, refs[CHECK_FAILURES_SHOWN:])
        # Rewriting a row places it in a new tuple. No provisional mismatch
        # from the first cut may be kept after this transaction.
        tamper(store, "UPDATE notes SET sealed=sealed WHERE id=?", (refs[-1]["id"],))
        final = store.phi_check(batch=2)
        assert final["ready"] and final["failed"] == [] and final["failures"] == 0
        assert final["by_key"] == first["by_key"]
        assert store.phi_check() == final


@pytest.mark.parametrize("pooled", [False, True], ids=["direct", "pooled"])
def test_postgres_commit_between_note_passes_remains_outside_the_survey(
    triage_agent: Agent, monkeypatch: pytest.MonkeyPatch, pooled: bool
) -> None:
    """A real input, its hash epoch and its new review note appear at the same cut."""
    from tests.conftest import postgres_target
    from tests.test_idempotency import pooled_database

    target = pooled_database if pooled else postgres_target
    with (
        target() as url,
        AuditStore(url, phi=ring(NEW)) as reader,
        AuditStore(url, phi=ring(NEW)) as writer,
    ):
        reviewed(writer, triage_agent, 1)
        before = reader.phi_check(batch=1)
        current = key_id(INPUT_HASH_KEY)
        assert before["hash_epochs"][current]["decisions"] == 1
        inspect = _rotation._note_mismatches
        changes = []

        def append(*args: Any) -> dict[int, int]:
            result = inspect(*args)
            changes.extend(reviewed(writer, triage_agent, 1))
            return result

        with monkeypatch.context() as patch:
            patch.setattr(_rotation, "_note_mismatches", append)
            assert reader.phi_check(batch=1) == before
        assert len(changes) == 1
        after = reader.phi_check(batch=1)
        assert after["ready"] and after["hash_epochs"][current]["decisions"] == 2
        for family in ("inputs", "notes"):
            assert after["by_key"][family][NOW] == 2 * before["by_key"][family][NOW]
        assert reader.verify(notes=True)["ok"]


def test_a_large_request_still_splits_before_the_final_correction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with AuditStore(tmp_path / "cap.db", phi=ring(NEW)) as store:
        (ref,) = _notes(store, ["one"])
        history = [ref] * (ROTATE_BATCH + 1)
        history[-2] = dict(ref, sha256="wrong")
        _references(store, history)
        pages = []
        original = SqliteSession.all

        def watch(db: SqliteSession, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
            result = original(db, sql, params)
            if result and "payload" in result[0]:
                pages.append(len(result))
            return result

        monkeypatch.setattr(SqliteSession, "all", watch)
        checked = store.phi_check(batch=10_000)
        assert pages == [ROTATE_BATCH, 1]
        assert checked["ready"] and checked["by_key"]["notes"] == {NOW: 1}


def test_a_concurrent_change_does_not_mix_two_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "cut.db"
    with AuditStore(path, phi=ring(NEW)) as writer:
        _references(writer, _notes(writer, ["one", "two"]))
        original = SqliteSession.all
        changed = False

        def replace_note(
            db: SqliteSession, sql: str, params: Sequence[Any] = ()
        ) -> list[dict[str, Any]]:
            nonlocal changed
            result = original(db, sql, params)
            if not changed and "FROM audit_events" in sql:
                changed = True
                tamper(writer, "UPDATE notes SET sealed='broken' WHERE id='two'")
            return result

        with AuditStore(path, phi=ring(NEW), read_only=True) as reader:
            monkeypatch.setattr(SqliteSession, "all", replace_note)
            assert reader.phi_check(batch=1)["ready"]
            assert changed
            assert reader.phi_check(batch=1)["failed"] == [
                {"kind": "note", "id": "two", "key": "invalid"}
            ]


def test_input_details_and_older_records_keep_their_hash_epochs(
    tmp_path: Path, triage_agent: Agent
) -> None:
    with AuditStore(tmp_path / "epochs.db", phi=ring(NEW, OLD)) as store:
        engine = Decision(triage_agent, store=store)
        ids = sorted(engine(message("refill")).id for _ in range(5))
        one, two, three, four, five = ids
        tamper(
            store,
            "UPDATE decision_inputs SET ciphertext='bad', details='bad' WHERE decision_id=?",
            (one,),
        )
        tamper(
            store,
            "UPDATE decision_inputs SET details=? WHERE decision_id=?",
            (ring(OLD).seal_details(two, {}), two),
        )
        tamper(store, "UPDATE decision_inputs SET details=NULL WHERE decision_id>?", (two,))
        tamper(
            store,
            "UPDATE decision_inputs SET ciphertext=? WHERE decision_id=?",
            (store.phi.encrypt(three, {}), three),
        )
        # Before the nesting limit, records could be deeper than json.loads takes.
        deep = '{"input_hash":"sha256:old","input":' + "[" * 1200 + "0" + "]" * 1200 + "}"
        tamper(store, "UPDATE decisions SET record=? WHERE id=?", (deep, four))
        tamper(
            store,
            "UPDATE decisions SET record=? WHERE id=?",
            (json.dumps({"input_hash": "hmac-sha256:previous:old"}), five),
        )
        for name, stamp in zip(ids, ["middle", "last", "first", "earlier", "old"], strict=True):
            tamper(store, "UPDATE decisions SET created_at=? WHERE id=?", (stamp, name))
        checked = store.phi_check(batch=1)
        assert checked == store.phi_check()
        assert checked["failed"] == [
            {"kind": "input", "id": one, "key": "invalid"},
            {"kind": "input", "id": two, "key": NOW},
            {"kind": "input", "id": three, "key": "input_hash"},
        ]
        assert checked["by_key"]["inputs"] == {"invalid": 1, NOW: 4, PREVIOUS: 1}
        assert checked["hash_epochs"] == {
            key_id(INPUT_HASH_KEY): {"decisions": 3, "first": "first", "last": "middle"},
            "sha256": {"decisions": 1, "first": "earlier", "last": "earlier"},
            "previous": {"decisions": 1, "first": "old", "last": "old"},
        }
        assert store._hash_epochs(2) == checked["hash_epochs"]


def test_an_unbindable_reference_cannot_hide_a_later_one(tmp_path: Path) -> None:
    with AuditStore(tmp_path / "ids.db", phi=ring(NEW)) as store:
        (ref,) = _notes(store, ["last"])
        _references(store, [None, None, dict(ref, sha256="wrong")])
        for seq, name in enumerate(["\ud800", ""], start=1):
            payload = json.dumps({"note_ref": {"id": name}})
            tamper(store, "UPDATE audit_events SET payload=? WHERE seq=?", (payload, seq))
        assert store.phi_check(batch=1)["failed"] == [
            {"kind": "note", "id": "last", "key": "commitment"}
        ]


class _Text(str):
    """An observable value, including when the reader applies str() to it."""

    def __str__(self) -> str:
        return self


def test_failures_keep_only_the_prefix_even_while_the_rest_are_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "prefix.db"
    with AuditStore(path, phi=ring(OLD)) as before:
        names = keep_inputs(before, CHECK_FAILURES_SHOWN + 41)
        _references(before, _notes(before, ["last"]))
        sealed_elsewhere(before)
    original = SqliteSession.all
    living: list[weakref.ReferenceType[_Text]] = []
    peaks = []

    def watch(db: SqliteSession, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        result = original(db, sql, params)
        for row in result:
            if "ciphertext" in row:
                row["decision_id"] = _Text(row["decision_id"])
                living.append(weakref.ref(row["decision_id"]))
        peaks.append(sum(ref() is not None for ref in living))
        return result

    with AuditStore(path, phi=ring(NEW, OLD), read_only=True) as store:
        monkeypatch.setattr(SqliteSession, "all", watch)
        checked = store.phi_check(batch=3)
    assert checked["failures"] == len(names) + 10
    assert checked["failed"] == [
        {"kind": "input", "id": name, "key": PREVIOUS} for name in names[:CHECK_FAILURES_SHOWN]
    ]
    assert len(living) == len(names) and max(peaks) <= CHECK_FAILURES_SHOWN + 3


@pytest.mark.parametrize("batch", [1, 2])
def test_value_pages_and_commitments_are_released_and_history_is_not_rescanned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: int
) -> None:
    with AuditStore(tmp_path / "pages.db", phi=ring(NEW)) as store:
        keep_inputs(store, 9)
        sealed_elsewhere(store)
        refs = _notes(store, [f"n-{i}" for i in range(23)])
        with store._db.session(exclusive=True) as db:
            store._append_many(db, "input.read", [("d", {"org": "org-a"})] * 120)
        _references(store, refs)
        for i in range(12):
            tamper(
                store, "INSERT INTO settings (name,value) VALUES (?, 'past')", (RETIRED + str(i),)
            )
        found: Counter[str] = Counter()
        peak: Counter[str] = Counter()
        living: dict[str, list[weakref.ReferenceType[_Text]]] = {}
        history: list[list[str]] = []
        sizes = []
        original = SqliteSession.all

        def tag(row: dict[str, Any], column: str) -> None:
            row[column] = _Text(row[column])
            tracked = living.setdefault(column, [])
            tracked.append(weakref.ref(row[column]))
            found[column] += 1
            peak[column] = max(peak[column], sum(ref() is not None for ref in tracked))

        def parse(payload: str) -> Any:
            parsed = json.loads(payload)
            if isinstance(parsed.get("note_ref"), dict):
                tag(parsed["note_ref"], "id")
                tag(parsed["note_ref"], "sha256")
            return parsed

        def watch(db: SqliteSession, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
            assert not db.exclusive and sql.lstrip().upper().startswith("SELECT")
            assert "OFFSET" not in sql.upper()
            result = original(db, sql, params)
            sizes.append(len(result))
            if "audit_events" in sql:
                plan = original(db, "EXPLAIN QUERY PLAN " + sql, params)
                history.append([entry["detail"] for entry in plan])
            if result and "sealed" in result[0]:
                assert not any(ref() is not None for ref in living.get("payload", []))
            for row in result:
                for column in ("payload", "ciphertext", "sealed", "token", "body", "data"):
                    if isinstance(row.get(column), str):
                        tag(row, column)
            return result

        monkeypatch.setattr(SqliteSession, "all", watch)
        monkeypatch.setattr(_rotation, "json", SimpleNamespace(loads=parse))
        checked = store.phi_check(batch=batch)
        assert checked["ready"] and checked["by_key"]["notes"] == {NOW: len(refs)}
        assert max(sizes) <= batch
        assert found["sha256"] == len(refs) and found["ciphertext"] == 9
        assert all(found[name] == 3 for name in ("data", "token", "body"))
        assert found["sealed"] >= len(refs)
        assert peak and max(peak.values()) <= batch, peak
        assert not any(ref() is not None for group in living.values() for ref in group)
        assert history and sum("SCAN audit_events" in plan for q in history for plan in q) <= 1
        assert not any("TEMP B-TREE" in plan for q in history for plan in q)


def test_analyzed_catalog_still_seeks_to_each_requested_event_and_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An IN list can become a full scan per batch with statistics, including stale ones."""
    with AuditStore(tmp_path / "plans.db", phi=ring(NEW)) as store:
        _references(store, _notes(store, [f"n{i:03}" for i in range(36)]))
        tamper(store, "ANALYZE")
        original = SqliteSession.all
        plans = []

        def watch(db: SqliteSession, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
            if "ORDER BY" not in sql and ("audit_events" in sql or "notes" in sql):
                if " AS place" in sql:
                    # Even a join to a single VALUES column hides a bare rowid on SQLite 3.40.
                    assert "notes.rowid AS place" in sql
                plan = original(db, "EXPLAIN QUERY PLAN " + sql, params)
                plans.append([entry["detail"] for entry in plan])
            return original(db, sql, params)

        monkeypatch.setattr(SqliteSession, "all", watch)
        assert store.phi_check(batch=22)["ready"]
        # At most two batches each of payloads, reference lookups (sizes and
        # values) and the ordered note pass. No lookup per individual note.
        assert 0 < len(plans) <= 8 and all(
            any("SEARCH audit_events" in step or "SEARCH notes" in step for step in plan)
            for plan in plans
        ), plans


def test_later_keyset_pages_do_not_walk_the_earlier_keys(
    tmp_path: Path, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SQLite can report an index search but seek to '' again and filter the prefix.
    Count VM instructions in the same single-row query early and late, without a timer."""
    with AuditStore(tmp_path / "seeks.db", phi=ring(NEW)) as store:
        engine = Decision(triage_agent, store=store)
        for _ in range(36):
            engine(message("refill"))
        _references(store, _notes(store, [f"n{i:03}" for i in range(36)]))
        original = SqliteSession.all
        work: dict[str, list[int]] = {
            table: [] for table in ("decision_inputs", "decisions", "notes")
        }

        def watch(db: SqliteSession, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
            steps = 0

            def tick() -> int:
                nonlocal steps
                steps += 1
                return 0

            db.connection.set_progress_handler(tick, 1)
            try:
                result = original(db, sql, params)
            finally:
                db.connection.set_progress_handler(None, 0)
            if "ORDER BY" in sql and result:
                # The input projection can itself read the corresponding decision.
                table = sql.rsplit(" FROM ", 1)[-1].split()[0]
                if table in work:
                    work[table].append(steps)
            return result

        monkeypatch.setattr(SqliteSession, "all", watch)
        assert store.phi_check(batch=1)["ready"]
        for counts in work.values():
            assert len(counts) == 36
            assert sum(counts[-6:]) < 2 * sum(counts[3:9]), counts


def test_oversized_values_travel_alone_and_do_not_stall_the_survey(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with AuditStore(tmp_path / "large.db", phi=ring(NEW)) as store:
        sealed_elsewhere(store)
        tamper(
            store,
            "UPDATE store_datasets SET data=? WHERE id='ds-1'",
            (store.phi.seal("dataset", "x" * 1024, "ds-1"),),
        )
        baseline = store.phi_check()
        assert baseline["ready"]
        original = SqliteSession.all
        pages: list[list[int]] = []

        def watch(db: SqliteSession, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
            result = original(db, sql, params)
            if result and "data" in result[0]:
                pages.append([len(row["data"].encode()) for row in result])
            return result

        monkeypatch.setattr(_rotation, "_CHECK_BYTES", 512, raising=False)
        monkeypatch.setattr(SqliteSession, "all", watch)
        assert store.phi_check() == baseline
        assert [len(page) for page in pages] == [1, 1, 1]
        assert pages[1][0] > 512
        # Exact fit, in encoded bytes. An altered value is still counted.
        tamper(store, "UPDATE store_datasets SET data='é'")
        pages.clear()
        monkeypatch.setattr(_rotation, "_CHECK_BYTES", 4)
        checked = store.phi_check()
        assert pages == [[2, 2], [2]]
        assert checked["by_key"]["datasets"] == {"invalid": 3}


@pytest.mark.parametrize("batch", [0, -1])
def test_non_positive_pages_cannot_skip_values_or_remove_the_bound(
    tmp_path: Path, batch: int
) -> None:
    with (
        AuditStore(tmp_path / "invalid.db", phi=ring(NEW)) as store,
        pytest.raises(MendariError, match="batch"),
    ):
        store.phi_check(batch=batch)


@pytest.mark.parametrize(
    "at", ["input", "referenced", "orphan", "dataset", "connection", "written"]
)
def test_a_failed_read_is_not_an_unopenable_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: str
) -> None:
    with AuditStore(tmp_path / "busy.db", phi=ring(NEW)) as store:
        keep_inputs(store, 1)
        _references(store, _notes(store, ["referenced"]))
        _notes(store, ["orphan"])
        sealed_elsewhere(store)
        original = PhiPolicy.open

        def busy(self: PhiPolicy, kind: Sealed, token: str, *ids: str) -> Any:
            if at == (ids[0] if kind == "note" else kind):
                raise StoreBusy("statement")
            return original(self, kind, token, *ids)

        monkeypatch.setattr(PhiPolicy, "open", busy)
        with pytest.raises(StoreBusy):
            store.phi_check(batch=1)
