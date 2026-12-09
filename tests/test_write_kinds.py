# SPDX-License-Identifier: Apache-2.0
"""A session's last step as a list of writes (ADR-0038, point 2; E3 batch 2,
notes/plans/e3-completion.md): `Insert`, `Update` and `Delete`, each with the rows it expects
to write, in one `Writes`, which `Session.commit_with` sends on both databases.

- **Property.** Over lists of the three kinds on two tables (a key of one column and one of
  two; an update's compare-and-set, matching or stale; the writes in any order), the tables
  after `commit_with` are what one statement a row leaves, and each write's count is what
  those statements counted, on SQLite and on Postgres.
- **The rules, refused when built** (`ValueError`, on either database alike): a row changed
  twice, an insert of a row another write names, a delete by a predicate beside another write
  of its table, a chain written but by the list's last insert, two guards, a write conditioned
  on a guard the list has not, a refusal none of whose writes expects a row, a write reading a
  table another write of its list writes (but the guard's allowance), and more than 32,766
  parameters (exactly that many are written, on both).
- **The counts' check.** A count no rule admits is `ChainWriteDiverged` before `COMMIT`,
  nothing kept: planted fault PF-11 (`tests/sim/planted.py`), a count the opening got wrong,
  is caught so. The connection is clean after it (the session's block sent `ROLLBACK`).
- **The guard.** A guarded list whose guard finds its row taken writes nothing it conditions,
  answers the fenced case (`fenced`, never `ChainWriteDiverged`) and keeps what it does not
  condition: a fenced claimant's usage row is in `usage_ledger` after, on SQLite as on
  Postgres. A guard whose predicate reads the table of a write it conditions reads it as it
  was before either write, on both.
- **A refusal's predicate** false: `ChainWriteRefused` naming its fact, nothing kept, the
  unconditioned writes included; true, everything written.
- **PF-7 on a converted test site**: a converted session's write cut while its `COMMIT` runs
  is looked up and answered busy, nothing kept; taken as kept without the look-up, it answers
  a write the store does not hold.
- **The writer pin** reads a `WITH` of updates and deletes (and the chain a converted session
  laid out) from the writes themselves: what each update set, nothing of a write a guard
  fenced.

Every value is synthetic."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psycopg
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from mendari import AuditStore
from mendari.core import failpoints
from mendari.core.audit._usage import USAGE_COLUMNS, USAGE_UPSERT
from mendari.core.db import (
    GUARD,
    MAX_WRITE_PARAMETERS,
    Backend,
    Delete,
    Insert,
    PostgresBackend,
    Read,
    Refusal,
    Update,
    Write,
    Writes,
)
from mendari.errors import ChainWriteDiverged, ChainWriteRefused, StoreBusy
from tests.conftest import POSTGRES_URL, postgres_target
from tests.sim.planted import LIST_FAULTS, WRITE_FAULTS
from tests.support import writer_pin
from tests.test_record_write import cut

BACKENDS = ["sqlite", "postgres"]
TABLES = (
    "CREATE TABLE probe_a (k TEXT PRIMARY KEY, n INTEGER, s TEXT)",
    "CREATE TABLE probe_b (k1 TEXT NOT NULL, k2 INTEGER NOT NULL, n INTEGER, s TEXT, "
    "PRIMARY KEY (k1, k2))",
    "CREATE TABLE probe_claims (k TEXT PRIMARY KEY, who TEXT)",
    "CREATE TABLE probe_stops (k TEXT PRIMARY KEY)",
)
KEYS = {"probe_a": ("k",), "probe_b": ("k1", "k2")}
SEEDED = 6  # rows each probe table starts with
DAY = "2026-12-08"


def seed_rows(table: str) -> list[tuple[Any, ...]]:
    if table == "probe_a":
        return [(f"a{i}", i, None if i % 2 else f"s{i}") for i in range(SEEDED)]
    return [("b", i, i * 10, None if i % 3 else f"t{i}") for i in range(SEEDED)]


def key_of(table: str, i: int) -> tuple[Any, ...]:
    return (f"a{i}",) if table == "probe_a" else ("b", i)


@contextmanager
def a_target(kind: str, folder: Path) -> Iterator[str]:
    if kind == "sqlite":
        yield str(folder / "audit.db")
        return
    with postgres_target() as url:
        yield url


@pytest.fixture(params=BACKENDS)
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[AuditStore]:
    with a_target(request.param, tmp_path) as target, AuditStore(target) as opened:
        with opened._db.session(exclusive=False) as db:
            for statement in TABLES:
                db.all(statement)
        yield opened


def reset(backend: Backend, prefix: str = "probe") -> None:
    with backend.session(exclusive=False) as db:
        for table in ("a", "b"):
            name = f"{prefix}_{table}"
            db.all(f"DELETE FROM {name}")
            for row in seed_rows(f"probe_{table}"):
                db.all(f"INSERT INTO {name} VALUES ({', '.join('?' for _ in row)})", row)
        db.all("DELETE FROM probe_claims")
        db.all("DELETE FROM probe_stops")


def rows_of(backend: Backend, table: str) -> list[tuple[Any, ...]]:
    keys = ", ".join(KEYS.get(table.replace("ref", "probe"), ("k",)))
    with backend.session(exclusive=False) as db:
        return [tuple(row.values()) for row in db.all(f"SELECT * FROM {table} ORDER BY {keys}")]


# -- the property ---------------------------------------------------------------------------


@st.composite
def lists(draw: st.DrawFn) -> list[Write]:
    """Up to one insert, one update and one delete a table, on rows no two of them name, in
    any order."""
    writes: list[Write] = []
    for table in ("probe_a", "probe_b"):
        existing = draw(st.permutations(range(SEEDED)))
        cut_at = draw(st.integers(0, SEEDED))
        updated, deleted = existing[:cut_at], existing[cut_at:]
        updated = updated[: draw(st.integers(0, len(updated)))]
        deleted = deleted[: draw(st.integers(0, len(deleted)))]
        width = 1 if table == "probe_a" else 2
        if draw(st.booleans()):
            new = draw(
                st.lists(st.integers(SEEDED, SEEDED + 20), min_size=1, max_size=4, unique=True)
            )
            rows = tuple(
                (
                    *key_of(table, i),
                    draw(st.integers(-5, 50)),
                    draw(st.none() | st.text("xyz", max_size=3)),
                )
                for i in new
            )
            writes.append(Insert(table, (*KEYS[table], "n", "s"), rows))
        if updated:
            columns = draw(st.sampled_from([("n",), ("s",), ("n", "s")]))
            compared = draw(st.sampled_from([(), ("n",)]))
            seeded = {row[:width]: row for row in seed_rows(table)}
            changed: list[tuple[Any, ...]] = []
            matching = 0
            for i in updated:
                key = key_of(table, i)
                values = tuple(
                    draw(st.integers(-5, 50))
                    if c == "n"
                    else draw(st.none() | st.text("xyz", max_size=3))
                    for c in columns
                )
                held: tuple[Any, ...] = ()
                if compared:
                    stale = draw(st.booleans())
                    current = seeded[key][width]
                    held = (current + 100 if stale else current,)
                    matching += not stale
                else:
                    matching += 1
                changed.append((*key, *values, *held))
            writes.append(
                Update(table, KEYS[table], columns, tuple(changed), compared, expected=matching)
            )
        if deleted:
            writes.append(Delete(table, KEYS[table], tuple(key_of(table, i) for i in deleted)))
    order = draw(st.permutations(range(len(writes))))
    return [writes[n] for n in order]


def one_statement_a_row(backend: Backend, writes: Sequence[Write]) -> list[int]:
    """The reference: each write's rows, one plain statement a row, on the `ref_` tables, in a
    plain session; each write's count."""
    counts = []
    same = "IS NOT DISTINCT FROM" if backend.kind == "postgres" else "IS"
    with backend.session(exclusive=False) as db:
        for write in writes:
            table = write.table.replace("probe", "ref")
            key = KEYS[write.table]
            matched = " AND ".join(f"{k} = ?" for k in key)
            count = 0
            if isinstance(write, Insert):
                for row in write.rows:
                    marks = ", ".join("?" for _ in row)
                    db.all(
                        f"INSERT INTO {table} ({', '.join(write.columns)}) VALUES ({marks})", row
                    )
                    count += 1
            elif isinstance(write, Update):
                for row in write.rows:
                    width = len(key)
                    values = row[width : width + len(write.columns)]
                    held = row[width + len(write.columns) :]
                    sets = ", ".join(f"{c} = ?" for c in write.columns)
                    compared = "".join(f" AND {c} {same} ?" for c in write.compared)
                    done = db.all(
                        f"UPDATE {table} SET {sets} WHERE {matched}{compared} RETURNING 1 AS one",
                        (*values, *row[:width], *held),
                    )
                    count += len(done)
            else:
                for each in write.keys:
                    done = db.all(f"DELETE FROM {table} WHERE {matched} RETURNING 1 AS one", each)
                    count += len(done)
            counts.append(count)
    return counts


@pytest.mark.parametrize("kind", BACKENDS)
@settings(
    max_examples=30,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)
@given(writes=lists())
def test_each_kind_s_rows_are_what_one_statement_a_row_leaves(
    kind: str, writes: list[Write], tmp_path_factory: pytest.TempPathFactory
) -> None:
    if kind == "postgres" and not POSTGRES_URL:
        pytest.skip("set MENDARI_TEST_DATABASE_URL to run the Postgres backend tests")
    folder = tmp_path_factory.mktemp("kinds")
    with a_target(kind, folder) as target, AuditStore(target) as opened:
        backend = opened._db
        with backend.session(exclusive=False) as db:
            for statement in TABLES:
                db.all(statement)
                if "probe_a" in statement or "probe_b" in statement:
                    db.all(statement.replace("probe", "ref"))
        reset(backend)
        reset(backend, "ref")
        want = one_statement_a_row(backend, writes)
        with backend.session(exclusive=True, reads=[]) as db:
            db.commit_with(writes, "")
            got = db.counts
        assert got == want
        for table in ("a", "b"):
            assert rows_of(backend, f"probe_{table}") == rows_of(backend, f"ref_{table}")


# -- the rules ------------------------------------------------------------------------------


A_ROW = Insert("probe_a", ("k", "n", "s"), (("a9", 1, "x"),))
CLAIM = Insert(
    "probe_claims", ("k", "who"), (("c1", "me"),), "ON CONFLICT (k) DO NOTHING", guard=True
)
EVENT = Insert(
    "audit_events",
    ("decision_id", "event", "payload", "created_at", "prev_hash", "hash", "writer"),
    (("d", "e", "{}", "t", "p", "h", 3),),
)
UPSERT = "ON CONFLICT (k) DO UPDATE SET n = excluded.n"
REFUSED_WHEN_BUILT: dict[str, list[Write] | Any] = {
    "a row changed twice": [
        Update("probe_a", ("k",), ("n",), (("a1", 1),)),
        Delete("probe_a", ("k",), (("a1",),)),
    ],
    "an insert of a row another names": [
        Insert("probe_a", ("k", "n", "s"), (("a1", 1, None),)),
        Update("probe_a", ("k",), ("n",), (("a1", 2),)),
    ],
    "a delete by a predicate beside another write of its table": [
        Delete("probe_a", where="n > 3", expected=2),
        A_ROW,
    ],
    "a chain written before the last write": [EVENT, A_ROW],
    "a chain written twice": [EVENT, EVENT],
    "two guards": [
        CLAIM,
        Insert(
            "probe_claims", ("k", "who"), (("c2", "me"),), "ON CONFLICT (k) DO NOTHING", guard=True
        ),
    ],
    "a write conditioned on a guard the list has not": [
        Update("probe_a", ("k",), ("n",), (("a1", 1),), when=GUARD)
    ],
    "a refusal whose writes expect no row": [
        Update("probe_a", ("k",), ("n",), (("a1", 1),), expected=0, when=Refusal("stop", "1 = 1"))
    ],
    "a refusal read by two predicates": [
        Update("probe_a", ("k",), ("n",), (("a1", 1),), when=Refusal("stop", "1 = 1")),
        Update("probe_b", ("k1", "k2"), ("n",), (("b", 1, 1),), when=Refusal("stop", "2 = 2")),
    ],
    "a write reading another write's table": [
        Update("probe_a", ("k",), ("n",), (("a1", 1),), where="EXISTS (SELECT 1 FROM probe_b)"),
        Delete("probe_b", ("k1", "k2"), (("b", 1),)),
    ],
    "a refusal reading a table its list writes": [
        Update(
            "probe_a",
            ("k",),
            ("n",),
            (("a1", 1),),
            when=Refusal("stop", "NOT EXISTS (SELECT 1 FROM probe_b)"),
        ),
        Delete("probe_b", ("k1", "k2"), (("b", 1),)),
    ],
    "two upserts of one key": [
        Insert("probe_a", ("k", "n"), (("x", 1),), UPSERT, expected=1),
        Insert("probe_a", ("k", "n"), (("x", 2),), UPSERT, expected=1),
    ],
    "two inserts that do nothing on a conflict, of one key": [
        Insert("probe_a", ("k", "n"), (("x", 1),), "ON CONFLICT (k) DO NOTHING", expected=1),
        Insert("probe_a", ("k", "n"), (("x", 2),), "ON CONFLICT (k) DO NOTHING", expected=0),
    ],
    "two plain inserts of one table": [
        Insert("probe_a", ("k", "n"), (("x", 1),)),
        Insert("probe_a", ("k", "n"), (("y", 2),)),
    ],
    "an upsert beside another write of its table": [
        Insert("probe_a", ("k", "n"), (("x", 1),), UPSERT, expected=1),
        Update("probe_a", ("k",), ("n",), (("a1", 2),)),
    ],
    "a predicate reading another write's table past a comma": [
        Update(
            "probe_a",
            ("k",),
            ("n",),
            (("a1", 1),),
            where="EXISTS (SELECT 1 FROM probe_claims, probe_b)",
        ),
        Delete("probe_b", ("k1", "k2"), (("b", 1),)),
    ],
    "an upsert's clause reading another write's table": [
        Insert(
            "probe_a",
            ("k", "n"),
            (("x", 1),),
            "ON CONFLICT (k) DO UPDATE SET n = excluded.n "
            "WHERE EXISTS (SELECT 1 FROM probe_b WHERE probe_b.k1 = 'b')",
            expected=1,
        ),
        Delete("probe_b", ("k1", "k2"), (("b", 1),)),
    ],
    "one parameter over the bound": [
        Insert("probe_a", ("k",), tuple((f"k{i}",) for i in range(MAX_WRITE_PARAMETERS + 1)))
    ],
}


@pytest.mark.parametrize("case", sorted(REFUSED_WHEN_BUILT))
def test_a_list_the_rules_refuse_is_refused_when_built(case: str) -> None:
    with pytest.raises(ValueError):
        Writes(tuple(REFUSED_WHEN_BUILT[case]))


@pytest.mark.parametrize(
    "build",
    [
        lambda: Insert("probe_a", ("k",), (("a",),), "ON CONFLICT (k) DO NOTHING"),  # no count
        lambda: Insert("probe_a", ("k",), (("a",),), guard=True),  # a guard that may not conflict
        lambda: Delete("probe_a", where="n > 1", expected=1, guard=True),  # a guard unkeyed
        lambda: Delete("probe_a", where="n > 1"),  # a predicate's count unsaid
        lambda: Update("probe_a", ("k",), ("k",), (("a1", "a2"),)),  # a key changed
        lambda: Update("probe_a", ("k",), ("n",), (("a1", 1), ("a1", 2))),  # a row twice
        lambda: Update("probe_a", ("k",), ("n",), (("a1", 1),), guard=True, when=GUARD),
        lambda: Insert("probe_a; DROP", ("k",), (("a",),)),
        lambda: Refusal("Stop!", "1 = 1"),
        lambda: Read("DELETE FROM probe_a"),
        lambda: Read("SELECT k FROM probe_a FOR UPDATE"),
    ],
)
def test_a_write_the_rules_refuse_is_refused_when_built(build: Any) -> None:
    with pytest.raises(ValueError):
        build()


def test_the_bound_s_parameters_are_written_on_both_databases(store: AuditStore) -> None:
    """Exactly 32,766 parameters, SQLite's bound and the lower of the two: written alike;
    one more is refused before anything is sent, on either."""
    rows = tuple((f"k{i}", i) for i in range(MAX_WRITE_PARAMETERS // 2))
    assert len(rows) * 2 == MAX_WRITE_PARAMETERS
    backend = store._db
    with backend.session(exclusive=True, reads=[]) as db:
        db.commit_with([Insert("probe_a", ("k", "n"), rows)], "")
        assert db.counts == [len(rows)]
    with backend.session(exclusive=False) as db:
        assert db.one("SELECT count(*) AS n FROM probe_a") == {"n": len(rows)}
    over = Insert("probe_a", ("k", "n", "s"), tuple((f"z{i}", i, "x") for i in range(10_923)))
    with (
        pytest.raises(ValueError, match="parameters at most"),
        backend.session(exclusive=True, reads=[]) as db,
    ):
        db.commit_with([over], "")
    with backend.session(exclusive=False) as db:
        assert db.one("SELECT count(*) AS n FROM probe_a WHERE k >= 'z'") == {"n": 0}


# -- the counts' check ----------------------------------------------------------------------


def delete_what_the_opening_read(backend: Backend) -> list[int]:
    """A converted test site: its opening reads the rows of `probe_a` with `n` under 4, and its
    write deletes them by that predicate, expecting as many rows as it read."""
    with backend.session(
        exclusive=True, reads=[Read("SELECT k FROM probe_a WHERE n < ?", (4,), lock=True)]
    ) as db:
        found = db.found[0]
        db.commit_with(
            [
                Delete("probe_a", where="n < ?", where_params=(4,), expected=len(found)),
                Insert("probe_claims", ("k", "who"), (("c1", "site"),)),
            ],
            "",
        )
        assert db.counts is not None
        return db.counts


def test_a_count_the_opening_got_wrong_is_caught_before_commit(
    store: AuditStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Planted fault PF-11: the opening's read misses a row, so the delete is expected to write
    one row fewer than it does. The counts' check refuses it before `COMMIT`
    (`ChainWriteDiverged`, naming tables and counts, never a value): nothing kept, the claim's
    unconditioned insert included, and the next session runs on a clean connection.
    Unplanted, the same site writes what it read."""
    backend = store._db
    reset(backend)
    before = rows_of(backend, "probe_a")
    with monkeypatch.context() as planted:
        LIST_FAULTS["PF-11"](planted)
        with pytest.raises(ChainWriteDiverged) as diverged:
            delete_what_the_opening_read(backend)
    assert "probe_a expected 3 wrote 4" in diverged.value.counts
    assert not any(value in diverged.value.counts for value in ("a0", "a1", "site"))
    assert rows_of(backend, "probe_a") == before
    assert rows_of(backend, "probe_claims") == []
    assert delete_what_the_opening_read(backend) == [4, 1]
    assert [row[0] for row in rows_of(backend, "probe_a")] == ["a4", "a5"]


def test_after_a_check_s_refusal_the_connection_and_the_pool_are_whole(
    store: AuditStore,
) -> None:
    """Refused by the counts' check on Postgres, the pipeline's `COMMIT` was skipped and the
    transaction left aborted: the session's block rolls it back, so each of the writers'
    connections, taken again, is idle and writes."""
    backend = store._db
    reset(backend)
    for _ in range(3):
        with pytest.raises(ChainWriteDiverged), backend.session(exclusive=True, reads=[]) as db:
            db.commit_with([Update("probe_a", ("k",), ("n",), (("a1", 7),), expected=2)], "")
    if isinstance(backend, PostgresBackend):
        assert backend._writers is not None
        with backend._writers.connection() as connection:
            assert connection.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
    with backend.session(exclusive=True, reads=[]) as db:
        db.commit_with([Update("probe_a", ("k",), ("n",), (("a1", 7),))], "")
    assert rows_of(backend, "probe_a")[1] == ("a1", 7, None)


# -- the guard ------------------------------------------------------------------------------


def usage(org: str) -> Insert:
    return Insert(
        "usage_ledger",
        USAGE_COLUMNS,
        ((DAY, org, "agent", "decision", 1, 1, 10, 5, 0.01),),
        USAGE_UPSERT,
    )


def claimed(backend: Backend, who: str, org: str) -> tuple[bool, list[int]]:
    """A claimant's list: its claim (the guard), the item it changes once it holds the claim,
    and its usage, which it keeps either way."""
    with backend.session(exclusive=True, reads=[]) as db:
        db.commit_with(
            [
                Insert(
                    "probe_claims",
                    ("k", "who"),
                    (("c1", who),),
                    "ON CONFLICT (k) DO NOTHING",
                    guard=True,
                ),
                Update("probe_a", ("k",), ("s",), (("a1", who),), when=GUARD),
                usage(org),
            ],
            "",
        )
        assert db.counts is not None
        return db.fenced, db.counts


def test_a_fenced_claimant_writes_nothing_its_guard_conditions_and_keeps_its_usage(
    store: AuditStore,
) -> None:
    """The first claimant takes the claim and writes all of its list; the second finds the claim
    taken: its guard writes no row, the update it conditions writes none, and the list is
    answered fenced (never `ChainWriteDiverged`), its usage row kept and counted, on SQLite
    (whose short count runs the rest and commits) as on Postgres."""
    backend = store._db
    reset(backend)
    assert claimed(backend, "first", "org-a") == (False, [1, 1, 1])
    assert claimed(backend, "second", "org-b") == (True, [0, 0, 1])
    assert rows_of(backend, "probe_claims") == [("c1", "first")]
    assert rows_of(backend, "probe_a")[1] == ("a1", 1, "first")
    with backend.session(exclusive=False) as db:
        kept = db.all("SELECT org, calls FROM usage_ledger WHERE day = ? ORDER BY org", (DAY,))
    assert kept == [{"org": "org-a", "calls": 1}, {"org": "org-b", "calls": 1}]


def test_a_short_guard_is_fenced_with_nothing_conditioned_on_it(store: AuditStore) -> None:
    """A guarded list with no write conditioned on the guard (a release of a reservation, a
    guard beside usage alone): its guard finding the row taken is still answered fenced, on both
    databases, and what it does not condition is kept."""
    backend = store._db
    reset(backend)
    with backend.session(exclusive=False) as db:
        db.all("INSERT INTO probe_claims (k, who) VALUES ('c1', 'other')")
    with backend.session(exclusive=True, reads=[]) as db:
        db.commit_with([CLAIM, A_ROW], "")
        assert (db.counts, db.fenced) == ([0, 1], True)
    assert rows_of(backend, "probe_claims") == [("c1", "other")]
    assert "a9" in [row[0] for row in rows_of(backend, "probe_a")]


def test_a_guard_over_its_count_diverges(store: AuditStore) -> None:
    """A guard that wrote more rows than expected (the opening read one claim taken that was
    not) is `ChainWriteDiverged`, nothing kept, with or without a write conditioned on it."""
    backend = store._db
    reset(backend)
    two = Insert(
        "probe_claims",
        ("k", "who"),
        (("c1", "me"), ("c2", "me")),
        "ON CONFLICT (k) DO NOTHING",
        expected=1,
        guard=True,
    )
    for rest in ([A_ROW], [Update("probe_a", ("k",), ("n",), (("a1", 9),), when=GUARD)]):
        with pytest.raises(ChainWriteDiverged), backend.session(exclusive=True, reads=[]) as db:
            db.commit_with([two, *rest], "")
    assert rows_of(backend, "probe_claims") == []
    assert rows_of(backend, "probe_a")[1] == ("a1", 1, None)


def test_a_keyed_delete_is_a_guard_whose_short_count_fences(store: AuditStore) -> None:
    """A guard delete (a compare-and-set: the row deleted only where it is still as read)
    returns its count and conditions the writes on it, on both databases: the first deletes
    the row and writes what it conditions; the second, the row gone, is fenced, nothing
    conditioned written."""
    backend = store._db
    reset(backend)
    gone = Delete("probe_a", ("k",), (("a1",),), where="n = ?", where_params=(1,), guard=True)
    then = Update("probe_b", ("k1", "k2"), ("n",), (("b", 1, 99),), when=GUARD)
    for counts, fenced in (([1, 1], False), ([0, 0], True)):
        with backend.session(exclusive=True, reads=[]) as db:
            db.commit_with([gone, then], "")
            assert (db.counts, db.fenced) == (counts, fenced)
    assert "a1" not in [row[0] for row in rows_of(backend, "probe_a")]
    assert rows_of(backend, "probe_b")[1] == ("b", 1, 99, None)


def test_an_insert_that_takes_a_row_over_where_a_predicate_holds_is_a_guard(
    store: AuditStore,
) -> None:
    """A guard insert whose conflict takes the row over only where a predicate holds (`DO
    UPDATE ... WHERE`, a key's row past its day): one row where it inserts or takes over, none
    (fenced) where the predicate is false, on both databases."""
    backend = store._db
    reset(backend)
    with backend.session(exclusive=False) as db:
        db.all("INSERT INTO probe_claims (k, who) VALUES ('c1', 'old')")
    taken = Insert(
        "probe_claims",
        ("k", "who"),
        (("c1", "me"),),
        "ON CONFLICT (k) DO UPDATE SET who = excluded.who WHERE probe_claims.who = 'old'",
        guard=True,
    )
    for counts, fenced in (([1, 1], False), ([0, 0], True)):
        with backend.session(exclusive=True, reads=[]) as db:
            db.commit_with([taken, Update("probe_a", ("k",), ("n",), (("a2", 7),), when=GUARD)], "")
            assert (db.counts, db.fenced) == (counts, fenced)
    assert rows_of(backend, "probe_claims") == [("c1", "me")]


@pytest.mark.parametrize("kind", ["counter", "unchained"])
def test_a_session_outside_the_lock_reads_in_its_opening(store: AuditStore, kind: str) -> None:
    """A counter's session and an unchained one read in their opening (on Postgres, in the
    round trip of their `BEGIN`), their rows in `found`, and send their write with `COMMIT`; the
    chain's head is not read, nor its lock taken."""
    backend = store._db
    reset(backend)
    reads = [Read("SELECT n FROM probe_a WHERE k = ?", ("a3",)), Read("SELECT 1 AS one")]
    opened = (
        backend.session(exclusive=False, counter=True, reads=reads)
        if kind == "counter"
        else backend.unchained(reads)
    )
    with opened as db:
        assert db.found == [[{"n": 3}], [{"one": 1}]]
        assert db.head_rows == {}
        n = db.found[0][0]["n"]
        db.commit_with(
            [Update("probe_a", ("k",), ("n",), (("a3", n + 1, n),), compared=("n",), guard=True)],
            "",
        )
        assert db.counts == [1]
    assert rows_of(backend, "probe_a")[3] == ("a3", 4, None)


def test_a_fenced_claimant_chains_nothing_it_laid_out(store: AuditStore) -> None:
    """ADR-0037 section 2, point 5: a fenced claimant's statement writes no chained row, and its
    `COMMIT` commits nothing chained. A converted session lays out an event, then writes a list
    whose guard is short: fenced, the laid out insert at 0 with what the guard conditions, the
    chain's events as many as before, its head the one before, and `verify` passing; the next
    session chains after that head."""
    backend = store._db
    reset(backend)
    with backend.session(exclusive=False) as db:
        db.all("INSERT INTO probe_claims (k, who) VALUES ('c1', 'other')")
    before = store.verify()
    with backend.session(exclusive=True, reads=[]) as db:
        head = db.head_rows.get("audit_events")
        (event,) = store._append_many(db, "deployment.recorded", [("site", {"id": "x"})])
        db.commit_with(
            [CLAIM, Update("probe_a", ("k",), ("n",), (("a1", 9),), when=GUARD), usage("org-a")],
            "",
        )
        assert (db.counts, db.fenced) == ([0, 0, 1, 0], True)
        assert "audit_events" not in db.heads
        assert db.head_rows.get("audit_events") == head
    assert event["seq"] is None
    after = store.verify()
    assert after["ok"] and after["events"] == before["events"]
    assert rows_of(backend, "probe_a")[1] == ("a1", 1, None)
    with backend.session(exclusive=True, reads=[]) as db:
        (next_event,) = store._append_many(db, "deployment.recorded", [("next", {"id": "x"})])
    assert next_event["seq"] is not None
    assert store.verify()["ok"] and store.verify()["events"] == before["events"] + 1


def test_a_guard_reads_the_table_of_a_write_it_conditions_as_before_either(
    store: AuditStore,
) -> None:
    """The guard's allowance: a guard (an update of the claim) whose predicate reads the table a
    write it conditions deletes from reads it as it was before either write, on both: the row
    is there for the guard, which so writes its row, and the delete then runs."""
    backend = store._db
    reset(backend)
    with backend.session(exclusive=False) as db:
        db.all("INSERT INTO probe_claims (k, who) VALUES ('c1', 'nobody')")
    with backend.session(exclusive=True, reads=[]) as db:
        db.commit_with(
            [
                Update(
                    "probe_claims",
                    ("k",),
                    ("who",),
                    (("c1", "me"),),
                    where="EXISTS (SELECT 1 FROM probe_a WHERE probe_a.k = 'a1')",
                    guard=True,
                ),
                Delete("probe_a", ("k",), (("a1",),), when=GUARD),
            ],
            "",
        )
        assert (db.counts, db.fenced) == ([1, 1], False)
    assert rows_of(backend, "probe_claims") == [("c1", "me")]
    assert "a1" not in [row[0] for row in rows_of(backend, "probe_a")]


# -- a refusal's predicate ------------------------------------------------------------------


def refusable(backend: Backend) -> list[int]:
    with backend.session(exclusive=True, reads=[]) as db:
        stop = Refusal("stop", "NOT EXISTS (SELECT 1 FROM probe_stops WHERE k = ?)", ("all",))
        db.commit_with(
            [
                usage("org-a"),
                Update("probe_a", ("k",), ("n",), (("a2", 99),), when=stop),
                Delete("probe_b", ("k1", "k2"), (("b", 2),), when=stop),
            ],
            "",
        )
        assert db.counts is not None
        return db.counts


def test_a_refusal_s_predicate_false_refuses_the_list_and_keeps_nothing(
    store: AuditStore,
) -> None:
    backend = store._db
    reset(backend)
    with backend.session(exclusive=False) as db:
        db.all("INSERT INTO probe_stops (k) VALUES ('all')")
    before = {table: rows_of(backend, table) for table in ("probe_a", "probe_b")}
    with pytest.raises(ChainWriteRefused) as refused:
        refusable(backend)
    assert refused.value.fact == "stop"
    assert {table: rows_of(backend, table) for table in before} == before
    with backend.session(exclusive=False) as db:
        assert db.all("SELECT * FROM usage_ledger WHERE day = ?", (DAY,)) == []
        db.all("DELETE FROM probe_stops")
    assert refusable(backend) == [1, 1, 1]
    assert rows_of(backend, "probe_a")[2] == ("a2", 99, "s2")


# -- PF-7 on a converted test site ------------------------------------------------------------


@pytest.fixture
def pg_store() -> Iterator[tuple[AuditStore, str]]:
    with postgres_target() as url, AuditStore(url) as opened:
        with opened._db.session(exclusive=False) as db:
            for statement in TABLES:
                db.all(statement)
        yield opened, url


@contextmanager
def a_slow_commit(url: str, pids: list[int]) -> Iterator[None]:
    """A claim's `COMMIT` takes 3 s (a deferred trigger that sleeps)."""
    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute(
            "CREATE FUNCTION slow_claim() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN PERFORM pg_sleep(3); RETURN NULL; END $$"
        )
        connection.execute(
            "CREATE CONSTRAINT TRIGGER slow_claim AFTER INSERT ON probe_claims "
            "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION slow_claim()"
        )
    try:
        yield
    finally:
        with psycopg.connect(url, autocommit=True) as connection:
            for pid in pids:
                connection.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))
            connection.execute("DROP TRIGGER slow_claim ON probe_claims")
            connection.execute("DROP FUNCTION slow_claim()")


def claim_cut_while_committing(store: AuditStore, url: str) -> tuple[BaseException | None, bool]:
    """A converted site's claim, with an event it chains, its round trip cut at once while its
    `COMMIT` runs: what it raised, and whether the claim is in the store after."""
    backend = store._db
    pids: list[int] = []
    raised: BaseException | None = None
    with (
        a_slow_commit(url, pids),
        failpoints.install({"db.commit.sent": cut(completed=False, url=url, pids=pids)}),
    ):
        try:
            with backend.session(
                exclusive=True, reads=[Read("SELECT k FROM probe_claims WHERE k = ?", ("c1",))]
            ) as db:
                assert db.found == [[]]
                store._append_many(db, "deployment.recorded", [("site", {"id": "x"})])
                db.commit_with([Insert("probe_claims", ("k", "who"), (("c1", "me"),))], "")
        except Exception as error:
            raised = error
    return raised, rows_of(backend, "probe_claims") != []


def test_a_converted_site_s_cut_write_is_looked_up(pg_store: tuple[AuditStore, str]) -> None:
    """Cut while its `COMMIT` runs, the converted session's write is looked up by the stamps of
    its opening (`xid`, `pid`): its backend ended, `StoreBusy`, nothing kept, neither the claim
    nor the event it chained; the next try writes both, and the chain verifies."""
    store, url = pg_store
    events = store.verify()["events"]
    raised, kept = claim_cut_while_committing(store, url)
    assert isinstance(raised, StoreBusy) and not kept
    assert store.verify()["events"] == events
    with store._db.session(exclusive=True, reads=[]) as db:
        store._append_many(db, "deployment.recorded", [("site", {"id": "x"})])
        db.commit_with([Insert("probe_claims", ("k", "who"), (("c1", "me"),))], "")
    assert rows_of(store._db, "probe_claims") == [("c1", "me")]
    checked = store.verify()
    assert checked["ok"] is True and checked["events"] == events + 1


def test_a_converted_site_s_cut_taken_as_kept_without_the_look_up_is_caught(
    pg_store: tuple[AuditStore, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Planted fault PF-7 on the converted site: answered as written, and not in the store."""
    store, url = pg_store
    WRITE_FAULTS["PF-7"](monkeypatch)
    raised, kept = claim_cut_while_committing(store, url)
    assert raised is None and not kept


# -- the writer pin -------------------------------------------------------------------------


@pytest.fixture
def a_pin_of_its_own(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The pin's collection, emptied for the test and put back after (what the run saw is the
    run's), with `probe_a.s` read as a document its writer updates."""
    seen: dict[str, dict[str, dict[str, set[str]]]] = {
        store: {"kinds": {}, "documents": {}} for store in writer_pin.STORES
    }
    monkeypatch.setattr(writer_pin, "_seen", seen)
    monkeypatch.setattr(writer_pin, "_values", {store: {} for store in writer_pin.STORES})
    monkeypatch.setitem(
        writer_pin.DOCUMENTS, ("probe_a", "s"), writer_pin.Document("engine", updated=True)
    )
    return seen


def test_the_writer_pin_reads_a_with_of_updates_and_deletes(
    store: AuditStore, a_pin_of_its_own: dict[str, Any]
) -> None:
    """A list of an update, a delete and a chain laid out by a converted session, on either
    database: the pin reads what the update set (its document's keys), and each chained event's
    payload keys, from the writes themselves; a write a short guard fenced is read as writing
    nothing."""
    backend = store._db
    reset(backend)
    with backend.session(exclusive=True, reads=[]) as db:
        store._append_many(db, "deployment.recorded", [("site", {"id": "x", "release": "r"})])
        db.commit_with(
            [
                Update("probe_a", ("k",), ("s",), (("a1", '{"set": 1}'),)),
                Delete("probe_b", ("k1", "k2"), (("b", 1),)),
            ],
            "",
        )
    engine = a_pin_of_its_own["engine"]
    assert engine["documents"] == {"probe_a.s": {"set"}}
    assert engine["kinds"] == {"deployment.recorded": {"id", "release"}}
    with backend.session(exclusive=False) as db:
        db.all("INSERT INTO probe_claims (k, who) VALUES ('c1', 'other')")
    with backend.session(exclusive=True, reads=[]) as db:
        db.commit_with(
            [
                Insert(
                    "probe_claims",
                    ("k", "who"),
                    (("c1", "me"),),
                    "ON CONFLICT (k) DO NOTHING",
                    guard=True,
                ),
                Update("probe_a", ("k",), ("s",), (("a2", '{"fenced": 1}'),), when=GUARD),
            ],
            "",
        )
        assert db.fenced
    assert engine["documents"] == {"probe_a.s": {"set"}}


# -- staged appends -------------------------------------------------------------------------


def test_a_converted_session_chains_what_it_laid_out_in_one_insert_last(
    store: AuditStore,
) -> None:
    """Two appends laid out in a converted session, and the write: the events are chained in one
    insert, after the session's other writes, in the order laid out, each given its `seq`; the
    head kept after them is the table's, and the chain verifies. An unconverted session appends
    as before."""
    backend = store._db
    reset(backend)
    with backend.session(exclusive=True, reads=[]) as db:
        first = store._append_many(db, "deployment.recorded", [("one", {"id": "x"})])
        second = store._append_many(
            db, "deployment.recorded", [("two", {"id": "x"}), ("three", {"id": "x"})]
        )
        assert [event["seq"] for event in first + second] == [None] * 3
        kept_head = db.heads["audit_events"]
        db.commit_with([Update("probe_a", ("k",), ("n",), (("a1", 5),))], "")
        assert db.counts == [1, 3]
    seqs = [event["seq"] for event in first + second]
    assert seqs == sorted(seqs) and None not in seqs
    with backend.session(exclusive=False) as db:
        head = db.one("SELECT seq, hash FROM audit_events ORDER BY seq DESC LIMIT 1")
        subjects = [
            row["decision_id"]
            for row in db.all("SELECT decision_id FROM audit_events WHERE seq >= ?", (seqs[0],))
        ]
    assert head is not None and head["hash"] == kept_head[0] == second[-1]["hash"]
    assert subjects == ["one", "two", "three"]
    with backend.session(exclusive=True) as db:  # unconverted: written as it appends
        (fourth,) = store._append_many(db, "deployment.recorded", [("four", {"id": "x"})])
        assert fourth["seq"] is not None
    assert store.verify()["ok"] is True


def test_a_converted_session_writes_what_it_laid_out_as_its_block_ends(
    store: AuditStore,
) -> None:
    """Laid out and never written by a `commit_with` of the caller's: the block's end writes it
    (`_flushed`), alone."""
    backend = store._db
    with backend.session(exclusive=True, reads=[]) as db:
        (event,) = store._append_many(db, "deployment.recorded", [("alone", {"id": "x"})])
    assert event["seq"] is not None
    assert store.verify()["ok"] is True


def test_the_registry_lays_out_its_event_in_a_converted_session(tmp_path: Path) -> None:
    """`record_event` in a converted session lays its event out; one naming a row it writes is
    refused there until the projection of batch 6."""
    from mendari.hub import registry as hub_registry

    target = str(tmp_path / "hub.db")
    registry = hub_registry.RegistryStore(target, migrate=True)
    try:
        backend = registry._db
        with backend.session(exclusive=True, reads=[]) as db:
            hub_registry.record_event(db, "namespace.created", "ns-laid", {"namespace": "ns-laid"})
            assert db.staged["hub_events"][1][0][0] == "ns-laid"
        with backend.session(exclusive=False) as db:
            assert db.one("SELECT subject FROM hub_events ORDER BY seq DESC LIMIT 1") == {
                "subject": "ns-laid"
            }
        with (
            pytest.raises(RuntimeError, match="converted"),
            backend.session(exclusive=True, reads=[]) as db,
        ):
            hub_registry.record_event(
                db, "namespace.created", "ns-row", {}, row=("namespace", "name = ?", ("x",))
            )
    finally:
        registry.close()
