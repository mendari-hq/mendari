# SPDX-License-Identifier: Apache-2.0
"""Small synthetic checks of evidence collected at every cut. No large trial here."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.support import bench_data as bench


@pytest.mark.parametrize("length", [0, 1, 3, 4, 21, 73])
def test_bounded_runs_match_the_old_bytes_with_duplicates_and_binary(
    length: int, tmp_path: Path
) -> None:
    from tests.support.bench_data_fixture import _row_digest
    from tests.support.bench_data_stream import sorted_hashes

    rows = [
        {"n": n % 5, "value": b"\x00\xff" if n % 2 else memoryview(b"bytes"), "name": "é"}
        for n in reversed(range(length))
    ]
    old = bench.digest(bench.encoded(sorted(map(_row_digest, rows))))
    assert sorted_hashes(map(_row_digest, rows), tmp_path, run_size=3, fan_in=2) == (length, old)
    assert not list(tmp_path.iterdir())


def test_runs_do_not_keep_rows_or_survive_a_failed_read(tmp_path: Path) -> None:
    from tests.support.bench_data_stream import sorted_hashes

    def hashes() -> Iterator[str]:
        for n in range(12):
            yield bench.digest(f"private {n}".encode())
        runs = [p for p in tmp_path.rglob("*") if p.is_file()]
        assert runs and all(b"private" not in p.read_bytes() for p in runs)
        raise ValueError("interrupted")

    with pytest.raises(ValueError, match="interrupted"):
        sorted_hashes(hashes(), tmp_path, run_size=3, fan_in=2)
    assert not list(tmp_path.iterdir())


def test_table_image_has_the_same_order_independent_digest_without_fetchall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari import AuditStore
    from mendari.core.db import SqliteSession
    from tests.support.bench_data_fixture import _image, _row_digest, groups

    with AuditStore(tmp_path / "synthetic.db") as store:
        for n in range(7):
            store.hold_automation(
                org=f"owner-{n}", agent_id=None, agent_digest=None, reason="test", set_by="op"
            )
        with store._db.snapshot() as db:
            tables = db.all(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
            sizes, hashes = {}, {}
            for table in (r["name"] for r in tables):
                rows = db.all(f'SELECT * FROM "{table}"')
                sizes[table] = len(rows)
                hashes[table] = bench.digest(bench.encoded(sorted(map(_row_digest, rows))))
            events = groups(db, "audit_events", "event")

        original = SqliteSession.all

        def limited(
            self: SqliteSession, sql: str, params: Sequence[Any] = ()
        ) -> list[dict[str, Any]]:
            assert "SELECT * FROM" not in sql
            return original(self, sql, params)

        monkeypatch.setattr(SqliteSession, "all", limited)
        assert _image(store, tmp_path) == {
            "rows": sizes,
            "by_event": events,
            "rows_sha256": bench.digest(bench.encoded(hashes)),
        }


def test_postgres_stream_uses_a_bounded_server_cursor() -> None:
    from tests.support.bench_data_stream import stream

    class Cursor:
        itersize = 0
        closed = False

        def execute(self, sql: str, params: Sequence[Any]) -> None:
            assert sql == "SELECT item WHERE id = %s" and params == (42,)

        def __iter__(self) -> Iterator[dict[str, int]]:
            assert 0 < self.itersize <= 512
            yield {"item": 7}

        def close(self) -> None:
            self.closed = True

    cursor = Cursor()

    class Connection:
        def cursor(self, *, name: str) -> Cursor:
            assert name
            return cursor

    class Database:
        kind = "postgres"
        connection = Connection()

    assert list(stream(Database(), "SELECT item WHERE id = ?", (42,))) == [{"item": 7}]
    assert cursor.closed


def test_scale_owners_wrap_before_the_tiny_and_empty_controls() -> None:
    from collections import Counter

    from tests.support.bench_data_engine import EMPTY, HOT, SECOND, owner

    assert owner(619, 0) != EMPTY
    assert owner(629, 1) != "e7-64"
    # Only exercise the allocator, including the end of the largest recipe.
    counts = Counter(owner(g, i) for g in range(1500) for i in range(10))
    assert set(counts) == {f"e7-{n:02d}" for n in range(63)}
    assert (counts[HOT], counts[SECOND], counts["e7-62"], counts[EMPTY]) == (12000, 1500, 2, 0)
    for g in (499, 609, 619, 629, 1099, 4999, 49_999, 499_999):
        assert owner(g, 0) == owner(g, 1) and owner(g, 1) in counts


def test_large_log_turn_budget_stops_a_stalled_signer_and_allows_a_final_short_turn() -> None:
    from mendari.core.log.integrator import MAX_EVENTS, Turn
    from tests.support.bench_data_fixture import drain

    class Signer:
        turns = 0

        def turn(self, *, introduce: bool) -> Turn:
            self.turns += 1
            assert introduce
            if self.turns == 103:
                return Turn(signed=True, introduced=True)
            return Turn(more=True)

    assert drain(Signer(), rotate=True, events=102 * MAX_EVENTS) == 103
    with pytest.raises(ValueError, match="catch up"):
        drain(Signer(), rotate=True, events=MAX_EVENTS)
    with pytest.raises(ValueError, match="catch up"):
        drain(Signer(), rotate=True)


def test_engineering_purge_evidence_is_constant_size_and_counts_all_commits() -> None:
    from tests.support.bench_data_engine import Batches

    series = Batches(1_000_000, compact=True)
    for n in range(2000):
        series.add(500, float(n + 1))
    report = series.result()
    assert isinstance(report, dict)
    assert report["count"] == 2000 and report["rows"] == 1_000_000
    assert report["elapsed_ms"] == sum(range(1, 2001))
    for key, ordinal in (("first", 1), ("middle", 1001), ("last", 2000)):
        assert report[key] == {"number": ordinal, "rows": 500, "elapsed_ms": float(ordinal)}
    assert len(bench.encoded(report)) < 512
    partial = Batches(501, compact=True)
    partial.add(500, 1.0)
    with pytest.raises(ValueError):
        partial.result()
    partial.add(1, 2.0)
    final = partial.result()
    assert isinstance(final, dict) and final["last"]["rows"] == 1
    with pytest.raises(ValueError):
        partial.add(1, 1.0)
