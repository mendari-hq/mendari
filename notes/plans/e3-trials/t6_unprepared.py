# SPDX-License-Identifier: Apache-2.0
"""T6 again as the engine runs it: prepare_threshold=None on every connection and pool (core/db.py),
in databases named rv2b_<hex>; plus "full", T6's sql+id with what batch 2b's statement carries:
events as arrays (one fixed text), the epoch's mark as conditional chain content, the head-time
grammar under a CASE, a hold stop and a risk approval read (top by text, then compared with the
expiry parsed as _instant does), the usage_ledger upsert, and one CASE raising refusals.
Run from the repository's root with uv run python <this> [main|reps|holds]."""
from __future__ import annotations

import json
import multiprocessing
import os
import statistics
import sys
import time
import uuid
from contextlib import contextmanager
from typing import Any

ROOT = os.getcwd()
sys.path.insert(0, os.path.join(ROOT, "notes/plans/e3-trials"))
sys.path.insert(0, ROOT)
import psycopg  # noqa: E402
import t6_hash_in_sql as t6  # noqa: E402
from common import DIRECT, ROUTES, host_port, load, through, with_database  # noqa: E402
from psycopg_pool import ConnectionPool  # noqa: E402

from tests.support.delay_proxy import proxy  # noqa: E402

PREPARE = None if os.environ.get("RV2B_PREPARE", "none") == "none" else 5
SECONDS = float(os.environ.get("T6_SECONDS", "8"))
GRAMMAR = (r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](\.[0-9]{1,6})?"
           r"(Z|[+-](0[0-9]|1[0-5]):[0-5][0-9])$")
OFFSET = r"(Z|[+-][0-9]{2}:[0-9]{2})$"
EXTRA = [
    "CREATE TABLE settings (name text PRIMARY KEY, value text)",
    "CREATE TABLE usage_ledger (org text, day text, provider text, calls integer, "
    "PRIMARY KEY (org, day, provider))",
    "CREATE TABLE automation_holds (id text PRIMARY KEY, org text, agent_id text, agent_digest text, "
    "set_at text, lifted_at text)",
    "INSERT INTO automation_holds SELECT 'h' || g, 'orgA', 'agent', NULL, '2026-01-01T00:00:00+00:00', "
    "'2026-01-02T00:00:00+00:00' FROM generate_series(1, 50) g",
    "CREATE TABLE governance_approvals (id text PRIMARY KEY, org text, agent_id text, agent_digest text, "
    "expires_at text, revoked_at text)",
    "INSERT INTO governance_approvals VALUES ('a1', 'orgA', 'agent', 'dg', '2099-01-01T00:00:00+00:00', NULL), "
    "('a0', 'orgA', 'agent', 'dg', '2098-01-01T00:00:00', NULL)",
]
FULL = (
    "WITH RECURSIVE "
    "h AS (SELECT l.seq, l.hash, l.created_at, n.now, (l.created_at IS NULL OR l.created_at ~ %(grammar)s) "
    "AS readable FROM (SELECT " + t6.NOW + " AS now) n LEFT JOIN (SELECT seq, hash, created_at FROM "
    "audit_events ORDER BY seq DESC LIMIT 1) l ON TRUE), "
    "t AS (SELECT h.seq, coalesce(h.hash, %(genesis)s) AS hash, h.readable, CASE WHEN %(clock)s::text IS NOT "
    "NULL THEN %(clock)s::text WHEN NOT h.readable OR h.created_at IS NULL THEN coalesce(%(now)s::text, h.now) "
    "WHEN h.created_at::timestamptz > coalesce(%(now)s::text, h.now)::timestamptz THEN h.created_at "
    "ELSE coalesce(%(now)s::text, h.now) END AS at FROM h), "
    "a AS (SELECT id, expires_at FROM governance_approvals WHERE org = 'orgA' AND agent_id = %(agent)s AND "
    "agent_digest = 'dg' AND revoked_at IS NULL ORDER BY expires_at DESC, id LIMIT 1), "
    "g AS (SELECT t.*, (SELECT id FROM automation_holds WHERE lifted_at IS NULL AND (org IS NULL OR org = "
    "'orgA') AND (agent_id IS NULL OR agent_id = %(agent)s) AND (agent_digest IS NULL OR agent_digest = 'dg') "
    "ORDER BY set_at, id LIMIT 1) AS hold, "
    "(SELECT CASE WHEN a.expires_at ~ %(offset)s THEN a.expires_at::timestamptz ELSE a.expires_at::timestamp "
    "AT TIME ZONE 'UTC' END > t.at::timestamptz FROM a) AS approval_live, (SELECT id FROM a) AS approval, "
    "EXISTS (SELECT 1 FROM settings WHERE name = %(mark)s) AS marked FROM t), "
    "ok AS (SELECT g.*, (g.readable AND g.hold IS NULL AND g.approval IS NOT DISTINCT FROM %(approval)s "
    "AND g.approval_live) AS ok FROM g), "
    "ev AS (SELECT row_number() OVER (ORDER BY o) AS i, s, k, b FROM ("
    "SELECT 0::bigint AS o, %(keys)s::text AS s, 'input_hash.epoch'::text AS k, %(mbody)s::text AS b FROM ok "
    "WHERE NOT ok.marked UNION ALL SELECT o, s, k, b FROM unnest(%(subjects)s::text[], %(kinds)s::text[], "
    "%(bodies)s::text[]) WITH ORDINALITY AS u(s, k, b, o)) x), "
    "c (i, prev, hash) AS (SELECT 0::bigint, NULL::text, ok.hash FROM ok UNION ALL "
    "SELECT ev.i, c.hash, encode(sha256(convert_to(c.hash || chr(31) || ev.s || chr(31) || ev.k || chr(31) "
    "|| ev.b || chr(31) || (SELECT at FROM ok), 'UTF8')), 'hex') FROM c JOIN ev ON ev.i = c.i + 1), "
    "s AS (INSERT INTO settings SELECT %(mark)s, at FROM ok WHERE ok AND NOT marked RETURNING 1), "
    "d AS (INSERT INTO decisions SELECT %(did)s, 'orgA', %(record)s, at FROM ok WHERE ok RETURNING 1), "
    "u AS (INSERT INTO usage_ledger SELECT 'orgA', left(at, 10), 'stub', 1 FROM ok WHERE ok "
    "ON CONFLICT (org, day, provider) DO UPDATE SET calls = usage_ledger.calls + 1 RETURNING 1), "
    "e AS (INSERT INTO audit_events (decision_id, event, payload, created_at, prev_hash, hash, writer) "
    "SELECT ev.s, ev.k, ev.b, ok.at, c.prev, c.hash, 3 FROM c JOIN ev USING (i) CROSS JOIN ok WHERE ok.ok "
    "ORDER BY i RETURNING 1) "
    "SELECT CASE WHEN NOT ok.readable THEN ('mendari.refused:head_time:' || ok.seq)::int "
    "WHEN ok.hold IS NOT NULL THEN ('mendari.refused:stop:hold=' || ok.hold)::int "
    "WHEN NOT (ok.approval IS NOT DISTINCT FROM %(approval)s AND ok.approval_live) THEN "
    "('mendari.refused:stop:approval=' || coalesce(ok.approval, '-'))::int "
    "ELSE 0 END AS refused, (SELECT count(*) FROM s) AS s, (SELECT count(*) FROM d) AS d, "
    "(SELECT count(*) FROM u) AS u, (SELECT count(*) FROM e) AS e, "
    "extract(epoch FROM clock_timestamp())::float8 AS ended FROM ok"
)


def full(conn: psycopg.Connection, n: int) -> float:
    did, record, events = t6.prepared(n)
    params = {"grammar": GRAMMAR, "offset": OFFSET, "genesis": t6.GENESIS, "clock": None, "now": None,
              "agent": "agent", "approval": "a1", "mark": "input_hash_epoch:k1", "keys": "keys",
              "mbody": '{"key_id":"k1"}', "subjects": [did] * len(events),
              "kinds": [k for k, _ in events], "bodies": [b for _, b in events], "did": did,
              "record": record}
    with conn.pipeline():
        conn.execute("BEGIN")
        xid = conn.execute("SELECT pg_current_xact_id()::text")
    assert xid.fetchone()[0]
    with conn.pipeline():
        g = conn.execute("SELECT pg_advisory_xact_lock(%s), extract(epoch FROM clock_timestamp())::float8",
                         (t6.KEY,))
        cur = conn.execute(FULL, params)
        conn.execute("COMMIT")
    row = cur.fetchone()
    assert row[0] == 0 and row[2] == 1 and row[3] == 1 and row[4] in (3, 4), row
    return (row[5] - g.fetchone()[1]) * 1000


FORMS = {"stage1": t6.stage1, "sql+id": t6.in_sql_id_first, "full": full}


def worker(url: str, form: str, callers: int, readers: int, seconds: float, out: Any) -> None:
    import threading
    kw = {"autocommit": True, "prepare_threshold": PREPARE}
    rpool = ConnectionPool(url, min_size=readers, max_size=readers, kwargs=kw)
    wpool = ConnectionPool(url, min_size=2, max_size=2, kwargs=kw)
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
    ts = [threading.Thread(target=caller, args=(k,)) for k in range(callers)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    out.put((done[0], time.perf_counter() - start, holds))
    rpool.close()
    wpool.close()


def contended(url: str, form: str, readers: int, distance_ms: int) -> dict[str, Any]:
    ctx = multiprocessing.get_context("spawn")
    with proxy(host_port(url), distance_ms / 1000, process=True) as p:
        purl = through(url, p.port)
        q = ctx.Queue()
        procs = [ctx.Process(target=worker, args=(purl, form, 16, readers, SECONDS, q)) for _ in range(4)]
        [pr.start() for pr in procs]
        got = [q.get() for _ in procs]
        [pr.join() for pr in procs]
    decisions = sum(g[0] for g in got)
    secs = max(g[1] for g in got)
    holds = [h for g in got for h in g[2]]
    return {"per_s": round(decisions / secs, 1), "hold_ms_p50": round(statistics.median(holds), 3),
            "lock_share": round(decisions / secs * statistics.mean(holds) / 1000, 2)}


def say(case: str, ok: bool | None, **f: Any) -> None:
    print(json.dumps({"trial": "T6u", "case": case, "ok": ok, "prepare_threshold": PREPARE,
                      "load": load(), **f}), flush=True)


@contextmanager
def database() -> Any:
    name = f"rv2b_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(DIRECT, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    try:
        yield name
    finally:
        with psycopg.connect(DIRECT, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def main(what: str) -> int:
    ok = True
    with database() as name:
        u = {r: with_database(url, name) for r, url in ROUTES.items()}
        with psycopg.connect(u["straight"], autocommit=True) as c:
            for s in t6.SCHEMA + EXTRA:
                c.execute(s)
        for route, url in u.items():
            if what in ("main", "holds"):
                for distance in (0, 1, 5):
                    with proxy(host_port(url), distance / 1000, process=True) as p:
                        with psycopg.connect(through(url, p.port), autocommit=True,
                                             prepare_threshold=PREPARE) as conn:
                            holds = {f: [FORMS[f](conn, n) for n in range(150)] for f in FORMS}
                    say(f"{route}: a lone caller's hold at {distance} ms, ms (server)", None,
                        **{f: {"p50": round(statistics.median(h), 3),
                               "p95": round(sorted(h)[int(0.95 * len(h))], 3)} for f, h in holds.items()})
            if what == "main":
                for distance in (1, 5):
                    for shape, readers in (("as served, 4 readers a process", 4), ("a reader each caller", 16)):
                        row = {}
                        for form in FORMS:
                            l0 = load()
                            row[form] = contended(url, form, readers, distance)
                            row[form]["load"] = f"{l0} -> {load()}"
                        v = t6.verify(url)
                        good = v["broken"] == 0 and v["time_back"] == 0
                        ok &= good
                        say(f"{route}: 4 x 16 callers, {shape}, {distance} ms", good, chain=v,
                            ratio_to_stage1={f: round(row[f]["per_s"] / row["stage1"]["per_s"], 2)
                                             for f in FORMS if f != "stage1"}, **row)
            if what == "reps":
                for distance in (1, 5):
                    runs: dict[str, list[dict[str, Any]]] = {"stage1": [], "full": []}
                    for rep in range(3):
                        for form in (("stage1", "full") if rep % 2 == 0 else ("full", "stage1")):
                            l0 = load()
                            r = contended(url, form, 4, distance)
                            r["load"] = f"{l0} -> {load()}"
                            runs[form].append(r)
                    v = t6.verify(url)
                    good = v["broken"] == 0 and v["time_back"] == 0
                    ok &= good
                    rates = {f: [r["per_s"] for r in rs] for f, rs in runs.items()}
                    spread = {f: round((max(x) - min(x)) / statistics.median(x), 3) for f, x in rates.items()}
                    pairs = [round(b / a, 2) for a, b in zip(rates["stage1"], rates["full"], strict=True)]
                    say(f"{route}: 3 interleaved pairs, as served, {distance} ms", good, chain=v, rates=rates,
                        spread=spread, pair_ratios=pairs, runs=runs)
    say("all", ok)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else "main"))
