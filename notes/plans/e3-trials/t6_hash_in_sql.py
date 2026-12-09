# SPDX-License-Identifier: Apache-2.0
"""T6 (plan section 4, for D1): the decision's write with the head read and hashed in SQL, in one
statement and no function, against stage 1's form.

- **stage1** (ADR-0033's w10p, as served today): the opening (`BEGIN`, the lock, the head and
  the database's time) one round trip; the events hashed in Python; the write (a decision, its
  three events) and `COMMIT` one round trip. The lock is held across one round trip.
- **sql** (T6): `BEGIN`, the lock, one statement and `COMMIT` in one pipeline: the statement
  reads the head, stamps the time (the head's own text where it is the later instant, compared
  as `timestamptz`, else the database's, as `clock.chain_timestamp`), hashes the events in
  chain order by a recursive `WITH`
  (`sha256(convert_to(prev || US || subject || US || kind || US || body || US || at))`) and
  inserts them. The lock is held for no round trip. One round trip in all: the transaction's
  id is not known before `COMMIT` is sent, so a cut answer cannot be looked up (ADR-0033 point 3).
- **sql+id**: as **sql**, with `BEGIN` and `pg_current_xact_id()` sent first, in a round trip
  of their own before the lock (ADR-0033 point 4: the id first): two round trips in all, as
  stage 1, and still none held under the lock.

Each event's body is canonical JSON made before the lock, in both. Measured:

1. the lock's hold at the server (from the lock's grant to the write's end) for a lone caller
   at 0, 1 and 5 ms (the delay proxy, in a process of its own);
2. decisions a second, 8 s a shape: 4 processes x 16 callers, each decision three reads on a
   reader (a model of a decision's other round trips) then its record, with 4 readers and 2
   writers a process (as served) and with a reader each caller, at 1 and 5 ms;
3. after each run, the chain verified in Python over every stored row.

Straight and through PgBouncer.
"""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import statistics
import time
import uuid
from typing import Any

import psycopg
from common import database, host_port, load, say, through, urls
from psycopg_pool import ConnectionPool
from tests.support.delay_proxy import proxy

T = "T6"
KEY = 6060
GENESIS = "0" * 64
US = "\x1f"
SECONDS = float(os.environ.get("T6_SECONDS", "8"))
NOW = """to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.MS"+00:00"')"""

SCHEMA = [
    "CREATE TABLE audit_events (seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, decision_id "
    "text NOT NULL, event text NOT NULL, payload text NOT NULL, created_at text NOT NULL, "
    "prev_hash text NOT NULL UNIQUE, hash text NOT NULL, writer integer)",
    "CREATE TABLE decisions (id text PRIMARY KEY, org text, record text, created_at text)",
    "CREATE TABLE items (id text PRIMARY KEY, v text)",
    "INSERT INTO items SELECT 'i' || g, md5(g::text) FROM generate_series(1, 1000) g",
]


def chain_hash(prev: str, subject: str, kind: str, body: str, at: str) -> str:
    return hashlib.sha256(US.join((prev, subject, kind, body, at)).encode()).hexdigest()


def prepared(n: int) -> tuple[str, str, list[tuple[str, str]]]:
    did = f"d-{uuid.uuid4().hex}"
    record = json.dumps({"id": did, "org": "orgA", "n": n, "answers": [{"label": "routine",
                         "confidence": 0.93}]}, sort_keys=True, separators=(",", ":"))
    events = [
        ("decision.created", json.dumps({"org": "orgA", "record_sha256": hashlib.sha256(
            record.encode()).hexdigest()}, sort_keys=True, separators=(",", ":"))),
        ("output.held", json.dumps({"org": "orgA", "slot": "reply"}, separators=(",", ":"))),
        ("action.proposed", json.dumps({"disposition": "held", "name": "reply", "org": "orgA"},
                                       separators=(",", ":"))),
    ]
    return did, record, events


def stage1(conn: psycopg.Connection, n: int) -> float:
    did, record, events = prepared(n)
    with conn.pipeline():
        conn.execute("BEGIN")
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (KEY,))
        head = conn.execute(
            f"SELECT extract(epoch FROM clock_timestamp())::float8, h.hash, h.created_at, {NOW} "
            "FROM (SELECT 1) s LEFT JOIN (SELECT hash, created_at FROM audit_events ORDER BY seq "
            "DESC LIMIT 1) h ON TRUE")
    granted, prev, last_at, now = head.fetchone()
    prev = prev or GENESIS
    at = last_at if last_at and last_at > now else now
    rows, params = [], []
    for kind, body in events:
        digest = chain_hash(prev, did, kind, body, at)
        rows.append("(%s, %s, %s, %s, %s, %s, 3)")
        params += [did, kind, body, at, prev, digest]
        prev = digest
    sql = (
        "WITH d AS (INSERT INTO decisions VALUES (%s, 'orgA', %s, %s) RETURNING 1), "
        "e AS (INSERT INTO audit_events (decision_id, event, payload, created_at, prev_hash, "
        f"hash, writer) VALUES {', '.join(rows)} RETURNING 1) "
        "SELECT extract(epoch FROM clock_timestamp())::float8 FROM (SELECT count(*) FROM e) a, "
        "(SELECT count(*) FROM d) b"
    )
    with conn.pipeline():
        cur = conn.execute(sql, [did, record, at, *params])
        conn.execute("COMMIT")
    return (cur.fetchone()[0] - granted) * 1000


IN_SQL = (
    "WITH RECURSIVE "
    "h AS (SELECT coalesce((SELECT hash FROM audit_events ORDER BY seq DESC LIMIT 1), %s) AS hash, "
    "(SELECT CASE WHEN l.created_at IS NOT NULL AND l.created_at::timestamptz > n.now::timestamptz "
    "THEN l.created_at ELSE n.now END FROM (SELECT " + NOW + " AS now) n LEFT JOIN (SELECT "
    "created_at FROM audit_events ORDER BY seq DESC LIMIT 1) l ON TRUE) AS at), "
    "ev (i, kind, body) AS (VALUES (1, %s, %s), (2, %s, %s), (3, %s, %s)), "
    "c (i, prev, hash) AS (SELECT 0, NULL::text, h.hash FROM h UNION ALL "
    "SELECT ev.i, c.hash, encode(sha256(convert_to(c.hash || chr(31) || %s || chr(31) || ev.kind "
    "|| chr(31) || ev.body || chr(31) || (SELECT at FROM h), 'UTF8')), 'hex') "
    "FROM c JOIN ev ON ev.i = c.i + 1), "
    "d AS (INSERT INTO decisions SELECT %s, 'orgA', %s, at FROM h RETURNING 1), "
    "e AS (INSERT INTO audit_events (decision_id, event, payload, created_at, prev_hash, hash, "
    "writer) SELECT %s, ev.kind, ev.body, (SELECT at FROM h), c.prev, c.hash, 3 FROM c JOIN ev "
    "USING (i) ORDER BY i RETURNING 1) "
    "SELECT extract(epoch FROM clock_timestamp())::float8 FROM (SELECT count(*) FROM e) a, "
    "(SELECT count(*) FROM d) b"
)


def in_sql(conn: psycopg.Connection, n: int) -> float:
    did, record, events = prepared(n)
    params = [GENESIS, *[x for kind_body in events for x in kind_body], did, did, record, did]
    with conn.pipeline():
        conn.execute("BEGIN")
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (KEY,))
        g = conn.execute("SELECT extract(epoch FROM clock_timestamp())::float8")
        cur = conn.execute(IN_SQL, params)
        conn.execute("COMMIT")
    return (cur.fetchone()[0] - g.fetchone()[0]) * 1000


def in_sql_id_first(conn: psycopg.Connection, n: int) -> float:
    did, record, events = prepared(n)
    params = [GENESIS, *[x for kind_body in events for x in kind_body], did, did, record, did]
    with conn.pipeline():
        conn.execute("BEGIN")
        xid = conn.execute("SELECT pg_current_xact_id()::text")
    assert xid.fetchone()[0]
    with conn.pipeline():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (KEY,))
        g = conn.execute("SELECT extract(epoch FROM clock_timestamp())::float8")
        cur = conn.execute(IN_SQL, params)
        conn.execute("COMMIT")
    return (cur.fetchone()[0] - g.fetchone()[0]) * 1000


FORMS = {"stage1": stage1, "sql": in_sql, "sql+id": in_sql_id_first}


def verify(url: str) -> dict[str, Any]:
    with psycopg.connect(url, autocommit=True) as c:
        rows = c.execute("SELECT decision_id, event, payload, created_at, prev_hash, hash FROM "
                         "audit_events ORDER BY seq").fetchall()
    prev, broken, back = GENESIS, 0, 0
    last_at = ""
    for subject, kind, body, at, prev_hash, digest in rows:
        if prev_hash != prev or chain_hash(prev, subject, kind, body, at) != digest:
            broken += 1
        if at < last_at:
            back += 1
        prev, last_at = digest, at
    return {"events": len(rows), "broken": broken, "time_back": back}


def worker(url: str, form: str, callers: int, readers: int, seconds: float, out: Any) -> None:
    import threading
    rpool = ConnectionPool(url, min_size=readers, max_size=readers, kwargs={"autocommit": True})
    wpool = ConnectionPool(url, min_size=2, max_size=2, kwargs={"autocommit": True})
    rpool.wait(60)
    wpool.wait(60)
    done = [0]
    holds: list[float] = []
    lock = threading.Lock()
    start = time.perf_counter()
    end = start + seconds

    def caller(k: int) -> None:
        n = 0
        while time.perf_counter() < end:
            n += 1
            for r in range(3):
                with rpool.connection() as c:
                    c.execute("SELECT v FROM items WHERE id = %s",
                              (f"i{(k * 31 + n + r) % 1000 + 1}",)).fetchone()
            with wpool.connection() as c:
                held = FORMS[form](c, n)
            with lock:
                done[0] += 1
                holds.append(held)
    threads = [threading.Thread(target=caller, args=(k,)) for k in range(callers)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    out.put((done[0], time.perf_counter() - start, holds))
    rpool.close()
    wpool.close()


def contended(url: str, form: str, readers: int, distance_ms: int) -> dict[str, Any]:
    ctx = multiprocessing.get_context("spawn")
    with proxy(host_port(url), distance_ms / 1000, process=True) as p:
        purl = through(url, p.port)
        q = ctx.Queue()
        procs = [ctx.Process(target=worker, args=(purl, form, 16, readers, SECONDS, q))
                 for _ in range(4)]
        [pr.start() for pr in procs]
        got = [q.get() for _ in procs]
        [pr.join() for pr in procs]
    decisions = sum(g[0] for g in got)
    secs = max(g[1] for g in got)
    holds = [h for g in got for h in g[2]]
    return {"per_s": round(decisions / secs, 1), "hold_ms_p50": round(statistics.median(holds), 3),
            "lock_share": round(decisions / secs * statistics.mean(holds) / 1000, 2)}


def main() -> int:
    ok = True
    with database("t6") as name:
        u = urls(name)
        with psycopg.connect(u["straight"], autocommit=True) as c:
            for s in SCHEMA:
                c.execute(s)
        for route, url in u.items():
            for distance in (0, 1, 5):
                with proxy(host_port(url), distance / 1000, process=True) as p:
                    with psycopg.connect(through(url, p.port), autocommit=True) as conn:
                        holds = {f: [FORMS[f](conn, n) for n in range(150)] for f in FORMS}
                say(T, f"{route}: a lone caller's hold at {distance} ms, ms (server)", None,
                    **{f: {"p50": round(statistics.median(h), 3),
                           "p95": round(sorted(h)[int(0.95 * len(h))], 3)}
                       for f, h in holds.items()})
            v = verify(url)
            good = v["broken"] == 0 and v["time_back"] == 0
            ok &= good
            say(T, f"{route}: the chain after the lone callers", good, **v)
            for distance in (1, 5):
                for shape, readers in (("as served, 4 readers a process", 4),
                                       ("a reader each caller", 16)):
                    row = {}
                    for form in FORMS:
                        l0 = load()
                        row[form] = contended(url, form, readers, distance)
                        row[form]["load"] = f"{l0} -> {load()}"
                    v = verify(url)
                    good = v["broken"] == 0 and v["time_back"] == 0
                    ok &= good
                    say(T, f"{route}: 4 x 16 callers, {shape}, {distance} ms", good, chain=v,
                        ratio_to_stage1={f: round(row[f]["per_s"] / row["stage1"]["per_s"], 2)
                                         for f in FORMS if f != "stage1"},
                        **row)
    say(T, "all", ok)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
