# SPDX-License-Identifier: Apache-2.0
"""T2 (plan section 4): a count guard in plain SQL, no function.

The write's main query compares each write's row count with the one Python expects and, where
one differs, raises an error of its own before `COMMIT` runs. Asks:

1. which form raises only when a count differs (a cast of a text built from the counts; the
   constant-folding trap of a cast of a literal shown beside it);
2. the error class and message psycopg reports;
3. what `COMMIT` sent after it in the same pipeline does, and that nothing is kept, straight
   and through PgBouncer, the connection idle and clean after `ROLLBACK`;
4. what the guard costs the write (median of 400 at 0 ms, with and without it);
5. on SQLite, the same check in process (`rowcount` of each statement), rolled back.
"""

from __future__ import annotations

import sqlite3
import statistics
import time
from typing import Any

import psycopg
from common import database, say, urls

T = "T2"

SETUP = [
    "CREATE TABLE decisions (id text PRIMARY KEY, org text, outcome text)",
    "CREATE TABLE api_keys (id text PRIMARY KEY, org text, revoked_at text)",
    "CREATE TABLE events (seq bigint GENERATED ALWAYS AS IDENTITY, subject text, kind text)",
]


def guard(expected: dict[str, int]) -> str:
    """The main query: a cast of a text naming the table, raised where a count differs."""
    parts, sources = [], []
    for name, n in expected.items():
        sources.append(f"(SELECT count(*) AS n FROM {name}) AS c_{name}")
        parts.append(
            f"CASE WHEN c_{name}.n <> {n} THEN ('mendari.diverged: {name} expected {n} wrote ' "
            f"|| c_{name}.n)::int END"
        )
    return f"SELECT {', '.join(parts)} FROM {', '.join(sources)}"


def the_write(n: int, *, revoke: str, expected_update: int, guarded: bool = True) -> str:
    withs = (
        f"WITH w_dec AS (INSERT INTO decisions SELECT 'd' || g || '-' || {n}, 'org1', 'auto' "
        "FROM generate_series(1, 2) g RETURNING 1), "
        f"w_key AS (UPDATE api_keys SET revoked_at = 'now' WHERE id = '{revoke}' RETURNING 1), "
        f"w_ev AS (INSERT INTO events (subject, kind) VALUES ('d{n}', 'key.revoked') RETURNING 1) "
    )
    if not guarded:
        return withs + "SELECT (SELECT count(*) FROM w_ev)"
    return withs + guard({"w_ev": 1, "w_dec": 2, "w_key": expected_update})


def pipeline(conn: psycopg.Connection, sql: str) -> tuple[Any, str]:
    """BEGIN in its own trip (as the opening is), then the write and COMMIT in one Sync."""
    conn.execute("BEGIN")
    error = None
    try:
        with conn.pipeline():
            conn.execute(sql)
            conn.execute("COMMIT")
    except psycopg.Error as e:
        error = e
    return error, conn.info.transaction_status.name


def run_pg(route: str, url: str) -> bool:
    ok_all = True
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("TRUNCATE decisions, api_keys, events")
        conn.execute("INSERT INTO api_keys SELECT 'k' || g, 'org1', NULL FROM generate_series(1, 9) g")
        # the trap: a cast of a literal is folded when the statement is planned
        conn.execute("BEGIN")
        try:
            conn.execute(
                "WITH w AS (INSERT INTO events (subject, kind) VALUES ('x', 'y') RETURNING 1) "
                "SELECT CASE WHEN (SELECT count(*) FROM w) <> 1 THEN 'diverged'::int END"
            )
            trap = None
        except psycopg.Error as e:
            trap = (type(e).__name__, e.sqlstate, str(e).splitlines()[0])
        conn.execute("ROLLBACK")
        say(T, f"{route}: a cast of a literal, counts equal", None, raised=trap,
            note="folded at plan time: raised although the count is right")
        # counts equal: committed
        error, status = pipeline(conn, the_write(1, revoke="k1", expected_update=1))
        kept = conn.execute("SELECT count(*) FROM decisions").fetchone()[0]
        ok = error is None and status == "IDLE" and kept == 2
        ok_all &= ok
        say(T, f"{route}: counts equal", ok, error=error and str(error), status=status, kept=kept)
        # a count differs (an update Python expected to change a row finds none): raised
        before = conn.execute("SELECT (SELECT count(*) FROM decisions), (SELECT count(*) FROM events)").fetchone()
        error, status = pipeline(conn, the_write(2, revoke="k-missing", expected_update=1))
        status_before_rollback = status
        conn.execute("ROLLBACK")
        after = conn.execute("SELECT (SELECT count(*) FROM decisions), (SELECT count(*) FROM events)").fetchone()
        locks = conn.execute(
            "SELECT count(*) FROM pg_locks WHERE pid = pg_backend_pid() AND locktype <> 'virtualxid' "
            "AND relation IS NOT NULL AND relation::regclass::text NOT LIKE 'pg_%'"
        ).fetchone()[0]
        ok = (
            error is not None and error.sqlstate == "22P02" and before == after
            and status_before_rollback == "INERROR" and conn.info.transaction_status.name == "IDLE"
        )
        ok_all &= ok
        say(T, f"{route}: a count differs", ok,
            error_class=type(error).__name__ if error else None,
            sqlstate=error.sqlstate if error else None,
            message=str(error).splitlines()[0] if error else None,
            commit_in_pipeline="skipped: the transaction is left aborted until ROLLBACK",
            status_after_sync=status_before_rollback, nothing_kept=before == after,
            status_after_rollback=conn.info.transaction_status.name, table_locks_after=locks)
        # cost: with and without the guard
        conn.execute("TRUNCATE decisions, events")
        times: dict[str, list[float]] = {"guarded": [], "unguarded": []}
        for i in range(400):
            for name, guarded in (("guarded", True), ("unguarded", False)):
                sql = the_write(10_000 + 2 * i + guarded, revoke="k2", expected_update=1,
                                guarded=guarded)
                t0 = time.perf_counter()
                conn.execute("BEGIN")
                with conn.pipeline():
                    conn.execute(sql)
                    conn.execute("COMMIT")
                times[name].append((time.perf_counter() - t0) * 1000)
        say(T, f"{route}: the write's time, ms, median of 400", None,
            guarded=round(statistics.median(times["guarded"]), 3),
            unguarded=round(statistics.median(times["unguarded"]), 3))
    return ok_all


def run_sqlite() -> bool:
    db = sqlite3.connect(":memory:", isolation_level=None)
    db.execute("CREATE TABLE decisions (id text PRIMARY KEY, org text, outcome text)")
    db.execute("CREATE TABLE api_keys (id text PRIMARY KEY, org text, revoked_at text)")
    db.execute("CREATE TABLE events (seq integer PRIMARY KEY AUTOINCREMENT, subject text, kind text)")
    db.execute("INSERT INTO api_keys VALUES ('k1', 'org1', NULL)")
    results = {}
    for revoke, label in (("k1", "counts equal"), ("k-missing", "a count differs")):
        db.execute("BEGIN IMMEDIATE")
        counts = {}
        counts["decisions"] = db.execute(
            f"INSERT INTO decisions VALUES ('a-{revoke}', 'org1', 'auto'), ('b-{revoke}', 'org1', 'auto')"
        ).rowcount
        counts["api_keys"] = db.execute(
            "UPDATE api_keys SET revoked_at = 'now' WHERE id = ?", (revoke,)
        ).rowcount
        counts["events"] = db.execute(
            "INSERT INTO events (subject, kind) VALUES ('d', 'key.revoked')"
        ).rowcount
        counts["conflict_do_nothing"] = db.execute(
            "INSERT INTO api_keys VALUES ('k1', 'org1', NULL) ON CONFLICT DO NOTHING"
        ).rowcount
        diverged = counts["api_keys"] != 1
        db.execute("ROLLBACK" if diverged else "COMMIT")
        results[label] = {"counts": counts, "rolled_back": diverged}
    kept = db.execute("SELECT count(*) FROM decisions").fetchone()[0]
    ok = (not results["counts equal"]["rolled_back"] and results["a count differs"]["rolled_back"]
          and kept == 2 and results["counts equal"]["counts"]["conflict_do_nothing"] == 0)
    say(T, "sqlite: rowcount per statement, in process", ok, kept=kept, **results)
    return ok


def main() -> int:
    with database("t2") as name:
        u = urls(name)
        with psycopg.connect(u["straight"], autocommit=True) as c:
            for s in SETUP:
                c.execute(s)
        ok = all([run_pg(route, url) for route, url in u.items()])
    ok = run_sqlite() and ok
    say(T, "all", ok)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
