# SPDX-License-Identifier: Apache-2.0
"""T7 (plan section 4, section 2.11): the pool's check only after idle, and a writing session
cut between its send and its answer.

    uv run python notes/plans/e3-trials/t7_check_after_idle.py              # the containers
    uv run python notes/plans/e3-trials/t7_check_after_idle.py --hosted \\
        --direct-url postgresql://... --pooler-url postgresql://... --idle-s 330

The second form is **the owner's**, on a Neon preview branch (never production): its direct
address only makes and drops a database of the trial's own (`e3trials_t7_<hex>`), everything
else goes through the pooled address, and `--idle-s` is past the branch's suspend timeout
(Neon's default is 5 minutes), so the compute is suspended when the idle connection is next
used. Nothing here was run against a hosted database by the trial's author.

Asks:

1. **What the check costs**: a reading session's checkout with the check (an empty statement,
   `_checked`) and without, through the delay proxy at 1 ms: round trips and time.
2. **A connection that died while idle** (locally: its backend ended with
   `pg_terminate_backend`; hosted: the compute suspended): with the check (idle longer than
   `CHECK_AFTER_IDLE_S`, 1 s) the check finds it and the pool takes another; without it (idle
   less than 1 s, or the check skipped) the session's first round trip, which commits nothing
   (`BEGIN` and its reads), fails, and the session is tried again on a new connection. Either
   way the work is done once.
3. **A writing session sent with its COMMIT in one trip** (W's (d): `BEGIN` and
   `pg_current_xact_id()` in its first trip, the usage upsert and `COMMIT` in its second), its
   connection cut on the client between the send and the answer: once the server has
   committed it (the look-up, `pg_xact_status`, says `committed`: not tried again), and while
   the server is still running it (`in progress`: its backend ended by `backend_xid`, then
   `aborted`, tried again). The usage row counts each write once.
"""

from __future__ import annotations

import argparse
import socket
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import psycopg
from common import DIRECT, POOLED, database, host_port, say, through, with_database
from tests.support.delay_proxy import proxy

T = "T7"
CHECK_AFTER_IDLE_S = 1.0


class Slot:
    """One pooled connection and when it was last given back."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.conn = psycopg.connect(url, autocommit=True)
        self.back = time.monotonic()
        self.reconnects = 0

    def renew(self) -> None:
        try:
            self.conn.close()
        except Exception:  # noqa: BLE001 - a dead connection's close may itself fail
            pass
        self.conn = psycopg.connect(self.url, autocommit=True)
        self.reconnects += 1

    def checkout(self, *, check: str) -> dict[str, Any]:
        """`check`: "always", "after_idle" or "never"."""
        idle = time.monotonic() - self.back
        checked = check == "always" or (check == "after_idle" and idle > CHECK_AFTER_IDLE_S)
        failed = False
        if checked:
            try:
                self.conn.execute("")
            except psycopg.OperationalError:
                failed = True
                self.renew()
        return {"idle_s": round(idle, 2), "checked": checked, "check_found_dead": failed}

    def give_back(self) -> None:
        self.back = time.monotonic()


def reading_session(conn: psycopg.Connection) -> None:
    """BEGIN, two reads and COMMIT in one pipeline (D5): its first trip commits nothing."""
    with conn.pipeline():
        conn.execute("BEGIN READ ONLY")
        conn.execute("SELECT v FROM items WHERE id = 'i1'")
        conn.execute("SELECT count(*) FROM items")
        conn.execute("COMMIT")


def run_session(slot: Slot, *, check: str) -> dict[str, Any]:
    """A session as the pool would run it: checkout, the session, one try again on a new
    connection where its first trip (which commits nothing) failed."""
    info = slot.checkout(check=check)
    tries = 0
    while True:
        tries += 1
        try:
            t0 = time.perf_counter()
            reading_session(slot.conn)
            info["first_trip_ms"] = round((time.perf_counter() - t0) * 1000, 1)
            break
        except psycopg.OperationalError as e:
            info.setdefault("failed_first_trip", f"{type(e).__name__}: {str(e).splitlines()[0][:90]}")
            if tries > 1:
                raise
            slot.renew()
    slot.give_back()
    info["tries"] = tries
    return info


def kill(direct_db_url: str) -> int:
    """End every backend of the trial's database but the admin's own (through the pooler,
    the pooler's server connections): what a server that went away leaves."""
    with psycopg.connect(direct_db_url, autocommit=True) as admin:
        return len(admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = "
            "current_database() AND pid <> pg_backend_pid()").fetchall())


def hosted_database(url: str, name: str) -> str:
    """`url` with the database `name`, its parameters (TLS among them) kept."""
    parts = urlsplit(url)
    return urlunsplit(parts._replace(path=f"/{name}"))


# ---- 3: a write sent with its COMMIT, cut ----

def cut(conn: psycopg.Connection) -> None:
    """Shut the connection's socket, as the client's watchdog does."""
    s = socket.socket(fileno=conn.pgconn.socket)
    try:
        s.shutdown(socket.SHUT_RDWR)
    finally:
        s.detach()


def status(url: str, xid: str) -> str | None:
    with psycopg.connect(url, autocommit=True) as c:
        return c.execute("SELECT pg_xact_status(%s::xid8)", (xid,)).fetchone()[0]


def one_write(url: str, *, slow_s: float, cut_when: str | None) -> dict[str, Any]:
    """A W (d) write: `BEGIN` and its id in one trip, the upsert and `COMMIT` in the next. With
    `cut_when` "committed" or "running", the connection is cut once the look-up says so; the
    look-up then decides: committed, done; aborted, tried again; in progress, its backend
    ended, then decided."""
    conn = psycopg.connect(url, autocommit=True)
    conn.execute("BEGIN")
    xid = conn.execute("SELECT pg_current_xact_id()::text").fetchone()[0]
    sql = ("WITH u AS (INSERT INTO usage_ledger VALUES ('day', 'orgA', 1) ON CONFLICT (day, org) "
           "DO UPDATE SET calls = usage_ledger.calls + 1 RETURNING 1) "
           "SELECT pg_sleep(%s) FROM u")
    outcome: dict[str, Any] = {"cut": cut_when}
    if cut_when is None:
        with conn.pipeline():
            conn.execute(sql, (slow_s,))
            conn.execute("COMMIT")
        conn.close()
        outcome["resolved"] = "answered"
        return outcome
    from psycopg import generators
    try:
        with conn.pipeline():
            conn.execute(sql, (slow_s,))
            conn.execute("COMMIT")
            conn.wait(generators.send(conn.pgconn))  # sent in full; its answer not read
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                now = status(url, xid)
                if (cut_when == "committed" and now == "committed") or (
                    cut_when == "running" and now == "in progress"
                ):
                    break
                time.sleep(0.02)
            outcome["status_at_cut"] = now
            cut(conn)
    except psycopg.Error as e:
        outcome["client_saw"] = type(e).__name__
    try:
        conn.close()
    except Exception:  # noqa: BLE001
        pass
    found = status(url, xid)
    if found == "in progress":  # ADR-0033's look-up: end its backend, then read again
        with psycopg.connect(url, autocommit=True) as c:
            c.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE "
                      "backend_xid::text = %s", (xid.split(":")[-1],))
        deadline = time.monotonic() + 10
        while found == "in progress" and time.monotonic() < deadline:
            time.sleep(0.05)
            found = status(url, xid)
    outcome["looked_up"] = found
    if found == "aborted":
        one_write(url, slow_s=0, cut_when=None)
        outcome["resolved"] = "aborted: tried again"
    elif found == "committed":
        outcome["resolved"] = "committed: not tried again"
    else:
        outcome["resolved"] = f"unknown ({found})"
    return outcome


def calls(url: str) -> int:
    with psycopg.connect(url, autocommit=True) as c:
        row = c.execute("SELECT calls FROM usage_ledger WHERE day = 'day'").fetchone()
        return row[0] if row else 0


def trial(direct: str, pooled: str, idle_s: float, hosted: bool) -> bool:
    ok_all = True
    with database("t7") as name:
        routes = {"pooler": hosted_database(pooled, name)} if hosted else {
            "straight": with_database(direct, name), "pgbouncer": with_database(pooled, name)}
        admin_db = hosted_database(direct, name) if hosted else with_database(direct, name)
        with psycopg.connect(admin_db, autocommit=True) as c:
            c.execute("CREATE TABLE items (id text PRIMARY KEY, v text)")
            c.execute("INSERT INTO items SELECT 'i' || g, md5(g::text) FROM generate_series(1, 100) g")
            c.execute("CREATE TABLE usage_ledger (day text, org text, calls int, PRIMARY KEY (day, org))")
        for route, url in routes.items():
            # 1. the check's cost at 1 ms
            if not hosted:
                with proxy(host_port(url), 0.001, process=True) as p:
                    slot = Slot(through(url, p.port))
                    figures: dict[str, Any] = {}
                    for check in ("always", "after_idle"):
                        times, trips = [], []
                        for _ in range(100):
                            p.reset()
                            t0 = time.perf_counter()
                            slot.checkout(check=check)
                            reading_session(slot.conn)
                            slot.give_back()
                            times.append((time.perf_counter() - t0) * 1000)
                            trips.append(p.counts().round_trips)
                        times.sort()
                        figures[check] = {"round_trips": max(trips), "p50_ms": round(times[50], 3)}
                    slot.conn.close()
                say(T, f"{route}: 1. a reading session at 1 ms, checked on every checkout or only "
                    "after 1 s idle (here: never idle)", None, **figures)
            # 2. a connection that died while idle
            for idle, check in ((idle_s, "after_idle"), (0.2, "after_idle"), (idle_s, "never")):
                slot = Slot(url)
                run_session(slot, check="never")
                ended = 0 if hosted else kill(admin_db)
                time.sleep(idle)
                try:
                    info = run_session(slot, check=check)
                    good = info["tries"] <= 2
                except psycopg.Error as e:
                    info, good = {"raised": f"{type(e).__name__}: {e}"}, False
                ok_all &= good
                say(T, f"{route}: 2. {'compute suspended' if hosted else 'backend ended'}, then "
                    f"idle {idle} s, check {check}", good, backends_ended=ended, **info)
                slot.conn.close()
            # 3. a writing session cut between its send and its answer
            before = calls(url)
            results = [
                one_write(url, slow_s=0.3, cut_when="committed"),
                one_write(url, slow_s=1.0, cut_when="running"),
                one_write(url, slow_s=0, cut_when=None),
            ]
            after = calls(url)
            good = after - before == 3 and all(r["resolved"] != "unknown" for r in results)
            ok_all &= good
            say(T, f"{route}: 3. three writes, two cut after their send", good,
                counted=after - before, writes=3, each=results)
    say(T, "all", ok_all)
    return ok_all


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--direct-url", default=DIRECT)
    parser.add_argument("--pooler-url", default=POOLED)
    parser.add_argument("--idle-s", type=float, default=2.0)
    parser.add_argument("--hosted", action="store_true")
    args = parser.parse_args(argv)
    if args.hosted:
        import common
        common.DIRECT = args.direct_url  # `database()` makes and drops it there
    return 0 if trial(args.direct_url, args.pooler_url, args.idle_s, args.hosted) else 1


if __name__ == "__main__":
    raise SystemExit(main())
