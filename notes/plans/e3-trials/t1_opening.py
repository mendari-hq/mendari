# SPDX-License-Identifier: Apache-2.0
"""T1 (plan section 4): the opening as one pipeline.

    uv run python notes/plans/e3-trials/t1_opening.py              # the containers
    uv run python notes/plans/e3-trials/t1_opening.py --hosted \\
        --direct-url postgresql://... --pooler-url postgresql://...

`BEGIN`, its `SET LOCAL`s, `arrived` (`clock_timestamp()`), the advisory lock, `granted` with
`xid` and `pid`, 1 to 6 parameterised reads (one `FOR UPDATE NOWAIT`), `read`, one Sync. Asks:

1. one round trip on the wire, counted by the delay proxy, for 1 to 6 reads, straight and
   through PgBouncer, and its time at 1 ms against a lone `SELECT 1`'s;
2. the lock taken first (each read's own `clock_timestamp()` at or after `granted`), each
   read's rows given;
3. through PgBouncer, one server connection from `BEGIN` to the write's `COMMIT` (the
   opening's `pid` is the write's), with 16 callers at once;
4. a lock that times out (`lock_timeout`) and a held row under `NOWAIT` (`55P03`) abort the
   rest of the pipeline (a sequence after them is not advanced), and after `ROLLBACK` the
   connection is idle and holds no advisory lock (by `pg_locks`);
5. with the lock held 400 ms by another session, `granted - arrived` reads the wait.

**Hosted** (`--hosted`, the owner's, on a Neon preview branch, never production): the direct
address makes and drops a database of the trial's own (`e3trials_t1_<hex>`) and its tables;
every case then runs on both routes, `straight` (the direct address) and `pooler` (the pooled
one, `-pooler` in its host), each URL's own query kept (TLS: `sslmode=require`,
`channel_binding=require`). The delay proxy reads the plaintext protocol and Neon routes by
TLS's SNI, so no proxy stands between: case 1 is proven by time over the real network instead
of a count. Per route, `--samples` rounds (40) of: a lone `SELECT 1` (one round trip, `rtt`),
then the opening with n reads, for n of 1 to 6, each followed by its write (untimed). The
opening's own `read - arrived` (`clock_timestamp()` on the server) is its server time
(`server`). **The rule:** for each n, the opening's p50 is at most `1.5 * rtt_p50 +
server_p50 + ALLOWANCE_MS` (2 ms, the client's own work on the bigger answer). Two round
trips would cost at least `2 * rtt_p50 + server_p50`, so the rule tells one from two only
where `0.5 * rtt_p50 > ALLOWANCE_MS`, a lone trip over 4 ms: below that (a client next to the
compute) the case says `conclusive: false` and fails, rather than pass on a margin that could
not see a second trip. Case 2 is checked on every timed opening. Case 5's window, 350 to 600
ms locally, is widened by the route's measured `rtt_p50` below and twice it above (the
holder's `COMMIT` and the opening's answer each cross the network), and the opening's
connection is made before the holder starts (a TLS connect to Neon takes several trips).
Nothing here was run against a hosted database by the trial's author.
"""

from __future__ import annotations

import argparse
import statistics
import threading
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import psycopg
from common import database, host_port, say, through, urls
from tests.support.delay_proxy import proxy

KEY = 4242
T = "T1"
# Hosted case 1: what the opening may take beyond 1.5 lone trips and its server time (ms).
ALLOWANCE_MS = 2.0


def setup(url: str) -> None:
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("CREATE TABLE chain (seq bigint GENERATED ALWAYS AS IDENTITY, hash text)")
        c.execute("CREATE TABLE items (id text PRIMARY KEY, org text, v text)")
        c.execute("CREATE SEQUENCE probe")
        with c.cursor() as cur:
            cur.executemany(
                "INSERT INTO items VALUES (%s, %s, %s)",
                [(f"i{n}", f"org{n % 3}", f"value {n}") for n in range(100)],
            )


READS = [
    (
        "SELECT id, v, extract(epoch FROM clock_timestamp())::float8 AS at FROM items "
        "WHERE id = %s",
        ("i1",),
    ),
    (
        "SELECT count(*) AS n, extract(epoch FROM clock_timestamp())::float8 AS at FROM items "
        "WHERE org = %s",
        ("org1",),
    ),
    (
        "SELECT id, extract(epoch FROM clock_timestamp())::float8 AS at FROM items "
        "WHERE id = %s FOR UPDATE NOWAIT",
        ("i2",),
    ),
    (
        "SELECT id, extract(epoch FROM clock_timestamp())::float8 AS at FROM items "
        "WHERE id = ANY(%s) ORDER BY id LIMIT 5",
        (["i3", "i4", "i5"],),
    ),
    (
        "SELECT seq, hash, extract(epoch FROM clock_timestamp())::float8 AS at FROM chain "
        "ORDER BY seq DESC LIMIT 1",
        (),
    ),
    (
        "SELECT v, extract(epoch FROM clock_timestamp())::float8 AS at FROM items "
        "WHERE id = %s AND org = %s",
        ("i7", "org1"),
    ),
]


def opening(
    conn: psycopg.Connection,
    reads: list[tuple[str, tuple]],
    *,
    lock_timeout: str = "5s",
    tail: str | None = None,
) -> dict[str, Any]:
    """The opening, one pipeline, one Sync. Returns the stamps and each read's rows."""
    with conn.pipeline():
        conn.execute("BEGIN ISOLATION LEVEL READ COMMITTED")
        conn.execute(f"SET LOCAL lock_timeout = '{lock_timeout}'")
        conn.execute("SET LOCAL statement_timeout = '5s'")
        arrived = conn.execute("SELECT extract(epoch FROM clock_timestamp())::float8")
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (KEY,))
        stamps = conn.execute(
            "SELECT pg_current_xact_id()::text AS xid, pg_backend_pid() AS pid, "
            "extract(epoch FROM clock_timestamp())::float8 AS granted"
        )
        cursors = [conn.cursor() for _ in reads]
        for cur, (sql, params) in zip(cursors, reads, strict=True):
            cur.execute(sql, params)
        after = conn.cursor()
        if tail:
            after.execute(tail)
        read = conn.execute("SELECT extract(epoch FROM clock_timestamp())::float8")
    xid, pid, granted = stamps.fetchone()
    return {
        "arrived": arrived.fetchone()[0],
        "xid": xid,
        "pid": pid,
        "granted": granted,
        "rows": [cur.fetchall() for cur in cursors],
        "read": read.fetchone()[0],
    }


def write(conn: psycopg.Connection) -> int:
    """The write and `COMMIT`, one pipeline: the server pid that ran the write."""
    with conn.pipeline():
        cur = conn.execute(
            "WITH ins AS (INSERT INTO chain (hash) VALUES (md5(random()::text)) RETURNING seq) "
            "SELECT pg_backend_pid() FROM ins"
        )
        conn.execute("COMMIT")
    return cur.fetchone()[0]


def hold_lock(url: str, seconds: float, started: threading.Event) -> None:
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("BEGIN")
        c.execute("SELECT pg_advisory_xact_lock(%s)", (KEY,))
        started.set()
        time.sleep(seconds)
        c.execute("COMMIT")


def hold_row(url: str, seconds: float, started: threading.Event) -> None:
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("BEGIN")
        c.execute("SELECT 1 FROM items WHERE id = 'i2' FOR UPDATE")
        started.set()
        time.sleep(seconds)
        c.execute("COMMIT")


def clean(conn: psycopg.Connection) -> dict[str, Any]:
    status = conn.info.transaction_status.name
    conn.execute("ROLLBACK")
    after = conn.info.transaction_status.name
    held = conn.execute(
        "SELECT count(*) FROM pg_locks WHERE pid = pg_backend_pid() AND locktype = 'advisory'"
    ).fetchone()[0]
    return {"status_before_rollback": status, "status_after": after, "advisory_held_after": held}


def hosted_database(url: str, name: str) -> str:
    """`url` with the database `name`, its parameters (TLS among them) kept."""
    parts = urlsplit(url)
    return urlunsplit(parts._replace(path=f"/{name}"))


def timed(route: str, url: str, samples: int) -> tuple[bool, float]:
    """Hosted cases 1 and 2: one round trip by time (the rule in the module's docstring), the
    lock first and each read's rows given on every opening. Returns whether all held, and the
    lone trip's p50 (ms)."""
    lone: list[float] = []
    opened: dict[int, list[float]] = {n: [] for n in range(1, 7)}
    server: dict[int, list[float]] = {n: [] for n in range(1, 7)}
    first_all: dict[int, bool] = dict.fromkeys(range(1, 7), True)
    given_all: dict[int, bool] = dict.fromkeys(range(1, 7), True)
    given_seen: dict[int, list[int]] = {}
    with psycopg.connect(url, autocommit=True) as conn:
        for _ in range(5):  # warm: the connection's first trips, the plans
            conn.execute("SELECT 1")
            opening(conn, READS)
            write(conn)
        for _ in range(samples):
            for n in range(1, 7):
                t0 = time.perf_counter()
                conn.execute("SELECT 1")
                lone.append((time.perf_counter() - t0) * 1000)
                t0 = time.perf_counter()
                got = opening(conn, READS[:n])
                opened[n].append((time.perf_counter() - t0) * 1000)
                write(conn)
                server[n].append((got["read"] - got["arrived"]) * 1000)
                first_all[n] &= all(r[-1] >= got["granted"] for rows in got["rows"] for r in rows)
                given = [len(rows) for rows in got["rows"]]
                given_all[n] &= all(g >= 1 for g in given[:4])
                given_seen[n] = given
    rtt = statistics.median(lone)
    conclusive = 0.5 * rtt > ALLOWANCE_MS
    ok_all = True
    for n in range(1, 7):
        p50, srv = statistics.median(opened[n]), statistics.median(server[n])
        limit = 1.5 * rtt + srv + ALLOWANCE_MS
        one_trip = p50 <= limit
        ok = conclusive and one_trip and first_all[n] and given_all[n]
        ok_all &= ok
        say(
            T,
            f"{route}: opening with {n} read(s), by time",
            ok,
            samples=samples,
            conclusive=conclusive,
            one_round_trip=one_trip,
            opening_p50_ms=round(p50, 3),
            select1_p50_ms=round(rtt, 3),
            server_p50_ms=round(srv, 3),
            limit_ms=round(limit, 3),
            two_trips_at_least_ms=round(2 * rtt + srv, 3),
            in_lone_trips=round((p50 - srv) / rtt, 3),
            lock_before_reads=first_all[n],
            rows_per_read=given_seen[n],
        )
    return ok_all, rtt


def run(route: str, url: str, *, hosted: bool = False, samples: int = 40) -> bool:
    if hosted:
        ok_all, rtt = timed(route, url, samples)
        return rest(route, url, ok_all, rtt_ms=rtt)
    ok_all = True
    # 1, 2: round trips by the proxy, the lock first, rows given
    with proxy(host_port(url)) as p:
        purl = through(url, p.port)
        with psycopg.connect(purl, autocommit=True) as conn:
            for n in range(1, 7):
                p.reset()
                got = opening(conn, READS[:n])
                trips = p.counts().round_trips
                write(conn)
                first = all(r[-1] >= got["granted"] for rows in got["rows"] for r in rows)
                given = [len(rows) for rows in got["rows"]]
                ok = trips == 1 and first and all(g >= 1 for g in given[:4] if g is not None)
                ok_all &= ok
                say(
                    T,
                    f"{route}: opening with {n} read(s)",
                    ok,
                    round_trips=trips,
                    lock_before_reads=first,
                    rows_per_read=given,
                    read_minus_granted_ms=round((got["read"] - got["granted"]) * 1000, 3),
                )
    # 1: time at 1 ms
    with proxy(host_port(url), 0.001, process=True) as p:
        purl = through(url, p.port)
        with psycopg.connect(purl, autocommit=True) as conn:
            lone, opened = [], []
            for _ in range(60):
                t0 = time.perf_counter()
                conn.execute("SELECT 1")
                lone.append((time.perf_counter() - t0) * 1000)
                t0 = time.perf_counter()
                opening(conn, READS)
                opened.append((time.perf_counter() - t0) * 1000)
                write(conn)
            from common import summary

            say(
                T,
                f"{route}: time at 1 ms, 6 reads against SELECT 1",
                None,
                select1_ms=summary(lone),
                opening_ms=summary(opened),
            )
    return rest(route, url, ok_all)


def rest(route: str, url: str, ok_all: bool, *, rtt_ms: float | None = None) -> bool:
    """Cases 3 to 5, on either mode; `rtt_ms` (hosted) widens case 5's window."""
    # 3: one server connection from BEGIN to COMMIT, 16 callers at once
    mismatched, sessions = [0], [0]

    def caller() -> None:
        with psycopg.connect(url, autocommit=True) as conn:
            for _ in range(40):
                got = opening(conn, READS[:2])
                pid = write(conn)
                sessions[0] += 1
                if pid != got["pid"]:
                    mismatched[0] += 1

    threads = [threading.Thread(target=caller) for _ in range(16)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    ok = mismatched[0] == 0
    ok_all &= ok
    say(
        T,
        f"{route}: one server connection BEGIN..COMMIT, 16 callers",
        ok,
        sessions=sessions[0],
        pid_changed=mismatched[0],
    )
    # 4: lock_timeout and NOWAIT abort the rest; the connection clean after
    for what, holder, kwargs, reads in (
        ("lock_timeout 300 ms", hold_lock, {"lock_timeout": "300ms"}, READS[:2]),
        ("row held, NOWAIT", hold_row, {}, READS[:3]),
    ):
        started = threading.Event()
        t = threading.Thread(target=holder, args=(url, 1.0, started))
        t.start()
        started.wait()
        with psycopg.connect(url, autocommit=True) as conn:
            before = conn.execute("SELECT last_value FROM probe").fetchone()[0]
            error = None
            t0 = time.perf_counter()
            try:
                opening(conn, reads, tail="SELECT nextval('probe')", **kwargs)
            except psycopg.Error as e:
                error = (type(e).__name__, e.sqlstate)
            took = (time.perf_counter() - t0) * 1000
            state = clean(conn)
            after = conn.execute("SELECT last_value FROM probe").fetchone()[0]
        t.join()
        with psycopg.connect(url, autocommit=True) as conn:
            state["advisory_held_anywhere_after"] = conn.execute(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND objid = %s",
                (KEY,),
            ).fetchone()[0]
        ok = (
            state["advisory_held_anywhere_after"] == 0
            and error is not None
            and error[1] == "55P03"
            and before == after
            and state["status_after"] == "IDLE"
            and state["advisory_held_after"] == 0
        )
        ok_all &= ok
        say(
            T,
            f"{route}: {what}",
            ok,
            error=error,
            refused_after_ms=round(took, 1),
            rest_aborted=before == after,
            **state,
        )
    # 5: the lock held 400 ms: granted - arrived reads the wait
    waits = []
    for _ in range(5):
        early = psycopg.connect(url, autocommit=True) if rtt_ms is not None else None
        started = threading.Event()
        t = threading.Thread(target=hold_lock, args=(url, 0.4, started))
        t.start()
        started.wait()
        with early or psycopg.connect(url, autocommit=True) as conn:
            got = opening(conn, READS[:1])
            write(conn)
        t.join()
        waits.append(round((got["granted"] - got["arrived"]) * 1000, 1))
    low, high = 350.0, 600.0
    if rtt_ms is not None:
        low, high = low - rtt_ms, high + 2 * rtt_ms
    ok = all(low <= w <= high for w in waits)
    ok_all &= ok
    say(
        T,
        f"{route}: lock held 400 ms, granted - arrived",
        ok,
        waits_ms=waits,
        window_ms=[round(low, 1), round(high, 1)],
    )
    return ok_all


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hosted", action="store_true")
    parser.add_argument("--direct-url")
    parser.add_argument("--pooler-url")
    parser.add_argument("--samples", type=int, default=40)
    args = parser.parse_args(argv)
    if not args.hosted:
        with database("t1") as name:
            u = urls(name)
            setup(u["straight"])
            ok = all([run(route, url) for route, url in u.items()])
        say(T, "all", ok)
        return 0 if ok else 1
    if not (args.direct_url and args.pooler_url):
        parser.error("--hosted takes --direct-url and --pooler-url")
    import common

    common.DIRECT = args.direct_url  # `database()` makes and drops it there
    with database("t1") as name:
        u = {
            "straight": hosted_database(args.direct_url, name),
            "pooler": hosted_database(args.pooler_url, name),
        }
        setup(u["straight"])
        ok = all([run(route, url, hosted=True, samples=args.samples) for route, url in u.items()])
    say(T, "all", ok)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
