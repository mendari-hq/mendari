# SPDX-License-Identifier: Apache-2.0
"""T8 (plan section 4; E3's charter, `notes/engineering.md`; ADR-0033 hands it here): one
statement against a sequencer.

Writers take `seq` from a sequence without the chain's lock and commit out of order. Asks
what a reader and `verify` see in the gap, and what ordering the hash then needs. Four parts,
straight and through PgBouncer:

1. **Forced order**: writer A takes seq n and holds; writer B takes n + 1 and commits first. A
   reader then sees n + 1 without n. Each hashed after the head it read: B read the head before
   A committed, so both name the same `prev_hash`, and the chain's unique index on it refuses
   one (B waits on A's uncommitted row, then `23505`).
2. **No lock, the hash in the writer, the unique index as the only order**: 8 writers for 5 s
   at 0 and 1 ms; how many commit and how many are refused (`23505`, tried again).
3. **A sequencer and a second pass**: writers insert unhashed rows (`seq` from the sequence,
   no lock, 1 in 20 rolled back after taking its `seq`); one sealer hashes the committed rows in
   `seq` order. A hole may be a writer still running or one rolled back, which only the end of
   every transaction that was running when the hole was seen tells apart (the sealer waits
   until `pg_snapshot_xmin` passes the `xmax` it saw). Sampled every 5 ms: the holes a reader
   sees, the unsealed rows `verify` cannot check; the seal's lag after each commit; the chain
   verified once the sealer has caught up.
4. **The lock, for reference**: stage 1's form (the head read with the lock, the write and
   `COMMIT` in one trip), the same 8 writers.
"""

from __future__ import annotations

import hashlib
import os
import random
import statistics
import threading
import time
import uuid
from typing import Any

import psycopg
from common import database, host_port, say, summary, through, urls
from tests.support.delay_proxy import proxy

T = "T8"
KEY = 8080
GENESIS = "0" * 64
SECONDS = float(os.environ.get("T8_SECONDS", "5"))


def h(prev: str, subject: str, at: str) -> str:
    return hashlib.sha256("\x1f".join((prev, subject, "kind", "{}", at)).encode()).hexdigest()


def reset(url: str) -> None:
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("DROP TABLE IF EXISTS ev; DROP SEQUENCE IF EXISTS ev_seq")
        c.execute("CREATE SEQUENCE ev_seq")
        c.execute("CREATE TABLE ev (seq bigint PRIMARY KEY DEFAULT nextval('ev_seq'), subject text, "
                  "created_at text, committed_at timestamptz, prev_hash text UNIQUE, hash text, "
                  "sealed_at timestamptz)")


def head(c: psycopg.Connection) -> str:
    row = c.execute("SELECT hash FROM ev WHERE hash IS NOT NULL ORDER BY seq DESC LIMIT 1").fetchone()
    return row[0] if row else GENESIS


def forced(url: str, route: str) -> None:
    reset(url)
    a = psycopg.connect(url, autocommit=True)
    b = psycopg.connect(url, autocommit=True)
    r = psycopg.connect(url, autocommit=True)
    a.execute("BEGIN")
    prev_a = head(a)
    seq_a = a.execute("INSERT INTO ev (subject, created_at, prev_hash, hash) VALUES ('A', 't', %s, "
                      "%s) RETURNING seq", (prev_a, h(prev_a, "A", "t"))).fetchone()[0]
    b.execute("BEGIN")
    prev_b = head(b)
    out: dict[str, Any] = {}

    def b_insert() -> None:
        try:
            out["b_seq"] = b.execute(
                "INSERT INTO ev (subject, created_at, prev_hash, hash) VALUES ('B', 't', %s, %s) "
                "RETURNING seq", (prev_b, h(prev_b, "B", "t"))).fetchone()[0]
            b.execute("COMMIT")
        except psycopg.Error as e:
            out["b_error"] = [type(e).__name__, e.sqlstate]
            b.execute("ROLLBACK")
    t = threading.Thread(target=b_insert)
    t.start()
    time.sleep(0.3)
    waiting = r.execute("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                        "AND datname = current_database()").fetchone()[0]
    a.execute("COMMIT")
    t.join()
    say(T, f"{route}: 1. A takes seq and holds; B hashes after the head it read", None,
        a_seq=seq_a, a_prev_is_genesis=prev_a == GENESIS, b_prev_is_genesis=prev_b == GENESIS,
        b_waited_on_a=waiting, **out)
    # without the hash (a sequencer): B commits n + 1 first, a reader sees the hole
    reset(url)
    a.execute("BEGIN")
    sa = a.execute("INSERT INTO ev (subject) VALUES ('A') RETURNING seq").fetchone()[0]
    sb = b.execute("INSERT INTO ev (subject) VALUES ('B') RETURNING seq").fetchone()[0]  # commits
    seen = [x[0] for x in r.execute("SELECT seq FROM ev ORDER BY seq").fetchall()]
    a.execute("COMMIT")
    after = [x[0] for x in r.execute("SELECT seq FROM ev ORDER BY seq").fetchall()]
    say(T, f"{route}: 1. a sequencer: A takes {sa} and holds, B takes {sb} and commits", None,
        reader_sees_before_a_commits=seen, reader_sees_after=after)
    for c in (a, b, r):
        c.close()


def no_lock(url: str, route: str, distance: float) -> None:
    reset(url)
    done, refused = [0], [0]
    end = time.perf_counter() + SECONDS
    with proxy(host_port(url), distance, process=True) as p:
        purl = through(url, p.port)

        def writer() -> None:
            with psycopg.connect(purl, autocommit=True) as c:
                while time.perf_counter() < end:
                    subject = uuid.uuid4().hex
                    try:
                        c.execute("BEGIN")
                        prev = head(c)
                        with c.pipeline():
                            c.execute("INSERT INTO ev (subject, created_at, prev_hash, hash) VALUES "
                                      "(%s, 't', %s, %s)", (subject, prev, h(prev, subject, "t")))
                            c.execute("COMMIT")
                        done[0] += 1
                    except psycopg.Error:
                        refused[0] += 1
                        c.execute("ROLLBACK")
        ts = [threading.Thread(target=writer) for _ in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
    say(T, f"{route}: 2. no lock, 8 writers, {distance * 1000:.0f} ms", None,
        committed_per_s=round(done[0] / SECONDS, 1), refused_per_s=round(refused[0] / SECONDS, 1),
        refused_share=round(refused[0] / max(1, done[0] + refused[0]), 3))


def locked(url: str, route: str, distance: float) -> None:
    reset(url)
    done = [0]
    end = time.perf_counter() + SECONDS
    with proxy(host_port(url), distance, process=True) as p:
        purl = through(url, p.port)

        def writer() -> None:
            with psycopg.connect(purl, autocommit=True) as c:
                while time.perf_counter() < end:
                    subject = uuid.uuid4().hex
                    with c.pipeline():
                        c.execute("BEGIN")
                        c.execute("SELECT pg_advisory_xact_lock(%s)", (KEY,))
                        cur = c.execute("SELECT hash FROM ev ORDER BY seq DESC LIMIT 1")
                    row = cur.fetchone()
                    prev = row[0] if row else GENESIS
                    with c.pipeline():
                        c.execute("INSERT INTO ev (subject, created_at, prev_hash, hash) VALUES "
                                  "(%s, 't', %s, %s)", (subject, prev, h(prev, subject, "t")))
                        c.execute("COMMIT")
                    done[0] += 1
        ts = [threading.Thread(target=writer) for _ in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
    say(T, f"{route}: 4. the lock (stage 1's form), 8 writers, {distance * 1000:.0f} ms", None,
        committed_per_s=round(done[0] / SECONDS, 1))


def sequencer(url: str, route: str, distance: float) -> bool:
    reset(url)
    done, rolled = [0], [0]
    stop = threading.Event()
    end = time.perf_counter() + SECONDS
    samples: dict[str, list[int]] = {"holes": [], "unsealed": []}
    sealer_stats = {"sealed": 0, "holes_skipped": 0, "passes": 0}
    with proxy(host_port(url), distance, process=True) as p:
        purl = through(url, p.port)

        def writer(k: int) -> None:
            rnd = random.Random(k)
            with psycopg.connect(purl, autocommit=True) as c:
                while time.perf_counter() < end:
                    back = rnd.random() < 0.05
                    with c.pipeline():
                        c.execute("BEGIN")
                        c.execute("INSERT INTO ev (subject, committed_at) VALUES (%s, "
                                  "clock_timestamp())", (uuid.uuid4().hex,))
                        c.execute("ROLLBACK" if back else "COMMIT")
                    if back:
                        rolled[0] += 1
                    else:
                        done[0] += 1

        def sealer() -> None:
            with psycopg.connect(url, autocommit=True) as c:
                last_seq, last_hash = 0, GENESIS
                hole: tuple[int, int] | None = None  # (seq, the xmax seen with it)
                while not stop.is_set() or c.execute(
                        "SELECT count(*) FROM ev WHERE hash IS NULL").fetchone()[0]:
                    sealer_stats["passes"] += 1
                    c.execute("BEGIN")
                    c.execute("SELECT pg_advisory_xact_lock(%s)", (KEY,))
                    snap = c.execute("SELECT pg_snapshot_xmin(pg_current_snapshot())::text::bigint, "
                                     "pg_snapshot_xmax(pg_current_snapshot())::text::bigint").fetchone()
                    rows = c.execute("SELECT seq, subject FROM ev WHERE seq > %s AND hash IS NULL "
                                     "ORDER BY seq LIMIT 500", (last_seq,)).fetchall()
                    updates = []
                    for seq, subject in rows:
                        if seq != last_seq + 1:
                            if hole is not None and hole[0] == last_seq + 1 and snap[0] >= hole[1]:
                                # every transaction running when it was first seen has ended,
                                # and the rows were read after that: it is a rollback's
                                sealer_stats["holes_skipped"] += seq - last_seq - 1
                                hole = None
                            else:
                                if hole is None or hole[0] != last_seq + 1:
                                    # first seen: the snapshot taken after the rows were read
                                    after = c.execute(
                                        "SELECT pg_snapshot_xmax(pg_current_snapshot())::text::"
                                        "bigint").fetchone()[0]
                                    hole = (last_seq + 1, after)
                                break
                        digest = h(last_hash, subject, "t")
                        updates.append((last_hash, digest, seq))
                        last_seq, last_hash = seq, digest
                    if updates:
                        with c.cursor() as cur:
                            cur.executemany("UPDATE ev SET prev_hash = %s, hash = %s, sealed_at = "
                                            "clock_timestamp(), created_at = 't' WHERE seq = %s",
                                            updates)
                        sealer_stats["sealed"] += len(updates)
                    c.execute("COMMIT")
                    if not updates:
                        time.sleep(0.002)

        def sampler() -> None:
            with psycopg.connect(url, autocommit=True) as c:
                while not stop.is_set():
                    row = c.execute(
                        "SELECT coalesce(max(seq), 0) - count(*), count(*) FILTER (WHERE hash IS NULL) "
                        "FROM ev").fetchone()
                    samples["holes"].append(row[0])
                    samples["unsealed"].append(row[1])
                    time.sleep(0.005)

        ws = [threading.Thread(target=writer, args=(k,)) for k in range(8)]
        others = [threading.Thread(target=sealer), threading.Thread(target=sampler)]
        [t.start() for t in ws + others]
        [t.join() for t in ws]
        stop.set()
        [t.join() for t in others]
    with psycopg.connect(url, autocommit=True) as c:
        lag = [r[0] for r in c.execute(
            "SELECT extract(epoch FROM sealed_at - committed_at) * 1000 FROM ev").fetchall()]
        rows = c.execute("SELECT subject, prev_hash, hash FROM ev ORDER BY seq").fetchall()
    prev, broken = GENESIS, 0
    for subject, prev_hash, digest in rows:
        if prev_hash != prev or h(prev, subject, "t") != digest:
            broken += 1
        prev = digest
    ok = broken == 0 and len(rows) == done[0] and sealer_stats["holes_skipped"] == rolled[0]
    say(T, f"{route}: 3. a sequencer and a sealer, 8 writers, {distance * 1000:.0f} ms", ok,
        committed_per_s=round(done[0] / SECONDS, 1), rolled_back=rolled[0], **sealer_stats,
        holes_seen_by_reader={"mean": round(statistics.mean(samples["holes"]), 2),
                              "max": max(samples["holes"])},
        unsealed_rows_seen={"mean": round(statistics.mean(samples["unsealed"]), 1),
                            "max": max(samples["unsealed"])},
        seal_lag_ms=summary(lag), chain_broken_links=broken, events=len(rows))
    return ok


def main() -> int:
    ok = True
    with database("t8") as name:
        for route, url in urls(name).items():
            forced(url, route)
            for distance in (0.0, 0.001):
                no_lock(url, route, distance)
                ok &= sequencer(url, route, distance)
                locked(url, route, distance)
    say(T, "all", ok)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
