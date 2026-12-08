# SPDX-License-Identifier: Apache-2.0
"""T5 (plan section 4, section 2.10): forced row-level security with a non-owner role.

Two databases of the same tables, one with policies forced (`FORCE ROW LEVEL SECURITY` on
`audit_events`, `decisions`, `usage_ledger`, `api_keys`, `invitations`, each `org =
current_setting('mendari.org')`), one without. The application acts as a role that owns no
table (`e3trials_app_<hex>`, made and dropped here), taken with `SET LOCAL ROLE` in the
opening's pipeline (PgBouncer here admits only the container's user; a deployment logs in as
the role), and sets its organization there (`set_config('mendari.org', $1, true)`). The
chain's head is read from `chain_heads` (a row a chain, no organization's data, no policy) and
updated by the write with the previous hash as its compare-and-set.

Three sites in the plan's shape (the opening one round trip, the write one): a decision's
record (decision, usage upsert, chained event, head), `revoke_api_key` (an update, an event,
the head) and `create_invitation` (an insert, an event, the head). Asks:

1. the round trips (delay proxy) and statements of each session, with and without the policies;
2. the head right with two organizations writing at once (4 callers each): the chain verified
   in Python over every row, `chain_heads` its last row; and what a head read from
   `audit_events` itself returns under the policies (the organization's own last row);
3. what the policies cost each write (median of 600 at 0 ms, client time, the opening and the
   write), straight and through PgBouncer.
"""

from __future__ import annotations

import hashlib
import json
import statistics
import threading
import time
import uuid
from typing import Any

import psycopg
from common import DIRECT, database, host_port, say, through, urls
from tests.support.delay_proxy import proxy

T = "T5"
KEY = 5050
GENESIS = "0" * 64
ROLE = f"e3trials_app_{uuid.uuid4().hex[:8]}"
TABLES = ["audit_events", "decisions", "usage_ledger", "api_keys", "invitations"]


def schema(url: str, forced: bool) -> None:
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("CREATE TABLE audit_events (seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, "
                  "org text NOT NULL, decision_id text, event text, payload text, created_at text, "
                  "prev_hash text UNIQUE, hash text)")
        c.execute("CREATE TABLE decisions (id text PRIMARY KEY, org text NOT NULL, outcome text)")
        c.execute("CREATE TABLE usage_ledger (day text, org text, purpose text, calls int, "
                  "PRIMARY KEY (day, org, purpose))")
        c.execute("CREATE TABLE api_keys (id text PRIMARY KEY, org text NOT NULL, revoked_at text)")
        c.execute("CREATE TABLE invitations (id text PRIMARY KEY, org text NOT NULL, email text)")
        c.execute("CREATE TABLE chain_heads (chain text PRIMARY KEY, seq bigint, hash text, "
                  "created_at text)")
        c.execute("INSERT INTO chain_heads VALUES ('audit_events', 0, %s, '')", (GENESIS,))
        for org in ("orgA", "orgB"):
            c.execute("INSERT INTO api_keys SELECT %s || '-k' || g, %s, NULL FROM "
                      "generate_series(1, 5000) g", (org, org))
        c.execute(f"GRANT SELECT, INSERT, UPDATE ON {', '.join(TABLES)}, chain_heads TO {ROLE}")
        if forced:
            for t in TABLES:
                c.execute(f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY")
                c.execute(f"ALTER TABLE {t} FORCE ROW LEVEL SECURITY")
                c.execute(f"CREATE POLICY org_rows ON {t} USING (org = current_setting("
                          "'mendari.org', true)) WITH CHECK (org = current_setting('mendari.org', true))")


def chain_hash(prev: str, subject: str, event: str, payload: str, created_at: str) -> str:
    return hashlib.sha256("\x1f".join((prev, subject, event, payload, created_at)).encode()).hexdigest()


def opening(conn: psycopg.Connection, org: str) -> tuple[int, str, str]:
    with conn.pipeline():
        conn.execute("BEGIN")
        conn.execute(f"SET LOCAL ROLE {ROLE}")
        conn.execute("SELECT set_config('mendari.org', %s, true)", (org,))
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (KEY,))
        head = conn.execute(
            "SELECT seq, hash, to_char(clock_timestamp() AT TIME ZONE 'UTC', "
            "'YYYY-MM-DD\"T\"HH24:MI:SS.US\"+00:00\"') FROM chain_heads WHERE chain = 'audit_events'")
    return head.fetchone()


def write(conn: psycopg.Connection, org: str, site: str, n: int, head: tuple) -> None:
    _, prev, now = head
    subject = f"{org}-{site}-{n}-{uuid.uuid4().hex[:6]}"
    payload = json.dumps({"org": org, "n": n}, sort_keys=True, separators=(",", ":"))
    kind = {"record": "decision.created", "revoke": "key.revoked", "invite": "invitation.created"}[site]
    digest = chain_hash(prev, subject, kind, payload, now)
    if site == "record":
        first = ("d AS (INSERT INTO decisions VALUES (%s, %s, 'auto') RETURNING 1), "
                 "u AS (INSERT INTO usage_ledger VALUES ('2026-12-08', %s, 'decision', 1) ON "
                 "CONFLICT (day, org, purpose) DO UPDATE SET calls = usage_ledger.calls + 1 "
                 "RETURNING 1), ")
        params: list[Any] = [subject, org, org]
        counts = "(SELECT count(*) FROM d) + (SELECT count(*) FROM u)"
        expect = 2
    elif site == "revoke":
        first = "d AS (UPDATE api_keys SET revoked_at = 'now' WHERE id = %s RETURNING 1), "
        params = [f"{org}-k{n % 5000 + 1}"]
        counts = "(SELECT count(*) FROM d)"
        expect = 1
    else:
        first = "d AS (INSERT INTO invitations VALUES (%s, %s, 'a@example.org') RETURNING 1), "
        params = [subject, org]
        counts = "(SELECT count(*) FROM d)"
        expect = 1
    sql = (
        f"WITH {first}"
        "e AS (INSERT INTO audit_events (org, decision_id, event, payload, created_at, prev_hash, "
        "hash) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING seq), "
        "h AS (UPDATE chain_heads SET seq = (SELECT max(seq) FROM e), hash = %s, created_at = %s "
        "WHERE chain = 'audit_events' AND hash = %s RETURNING 1) "
        f"SELECT CASE WHEN {counts} <> {expect} OR (SELECT count(*) FROM e) <> 1 OR "
        "(SELECT count(*) FROM h) <> 1 THEN ('mendari.diverged: ' || "
        f"({counts}) || '/' || (SELECT count(*) FROM h))::int END"
    )
    params += [org, subject, kind, payload, now, prev, digest, digest, now, prev]
    with conn.pipeline():
        conn.execute(sql, params)
        conn.execute("COMMIT")


def verify(url: str) -> dict[str, Any]:
    with psycopg.connect(url, autocommit=True) as c:  # the container's user: no policy applies
        rows = c.execute("SELECT seq, decision_id, event, payload, created_at, prev_hash, hash "
                         "FROM audit_events ORDER BY seq").fetchall()
        head = c.execute("SELECT seq, hash FROM chain_heads").fetchone()
    prev, broken = GENESIS, 0
    for _seq, subject, event, payload, created_at, prev_hash, digest in rows:
        if prev_hash != prev or chain_hash(prev, subject, event, payload, created_at) != digest:
            broken += 1
        prev = digest
    return {"events": len(rows), "broken_links": broken,
            "head_is_last": head == (rows[-1][0], rows[-1][6]) if rows else None}


def counted(url: str, forced: bool, route: str) -> bool:
    with proxy(host_port(url)) as p:
        with psycopg.connect(through(url, p.port), autocommit=True) as conn:
            trips = {}
            for site in ("record", "revoke", "invite"):
                p.reset()
                head = opening(conn, "orgA")
                a = p.counts().round_trips
                write(conn, "orgA", site, 1, head)
                trips[site] = [a, p.counts().round_trips - a]
    ok = all(v == [1, 1] for v in trips.values())
    say(T, f"{route}: round trips (opening, write) by site, {'forced' if forced else 'none'}",
        ok, trips=trips, statements_under_lock=1)
    return ok


def two_orgs(url: str, route: str) -> bool:
    errors: list[str] = []
    before = verify(url)["events"]

    def caller(org: str, k: int) -> None:
        with psycopg.connect(url, autocommit=True) as conn:
            for n in range(150):
                site = ("record", "revoke", "invite")[n % 3]
                try:
                    write(conn, org, site, k * 1000 + n, opening(conn, org))
                except psycopg.Error as e:
                    errors.append(f"{type(e).__name__}: {str(e).splitlines()[0]}")
                    conn.execute("ROLLBACK")
    threads = [threading.Thread(target=caller, args=(org, k)) for org in ("orgA", "orgB")
               for k in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    v = verify(url)
    # what a head read from audit_events itself gives under the policies
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("BEGIN")
        c.execute(f"SET LOCAL ROLE {ROLE}")
        c.execute("SELECT set_config('mendari.org', 'orgA', true)")
        seen = c.execute("SELECT seq FROM audit_events ORDER BY seq DESC LIMIT 1").fetchone()
        total_seen = c.execute("SELECT count(*) FROM audit_events").fetchone()[0]
        c.execute("ROLLBACK")
        true_head = c.execute("SELECT seq FROM chain_heads").fetchone()
    ok = not errors and v["broken_links"] == 0 and v["head_is_last"] and v["events"] - before == 1200
    say(T, f"{route}: two organizations, 4 callers each, 150 writes a caller", ok,
        errors=errors[:3], error_count=len(errors), **v,
        orgA_head_read_from_audit_events=seen and seen[0], chain_heads_seq=true_head[0],
        orgA_rows_visible=total_seen)
    return ok


def cost(urls_by: dict[str, str], route: str) -> None:
    out = {}
    for label, url in urls_by.items():
        o, w = [], []
        with psycopg.connect(url, autocommit=True) as conn:
            for n in range(600):
                site = ("record", "revoke", "invite")[n % 3]
                t0 = time.perf_counter()
                head = opening(conn, "orgA")
                t1 = time.perf_counter()
                write(conn, "orgA", site, 50_000 + n, head)
                t2 = time.perf_counter()
                o.append((t1 - t0) * 1000)
                w.append((t2 - t1) * 1000)
        out[label] = {"opening_ms_p50": round(statistics.median(o), 3),
                      "write_ms_p50": round(statistics.median(w), 3)}
    say(T, f"{route}: cost at 0 ms, median of 600", None, **out)


def main() -> int:
    ok = True
    with psycopg.connect(DIRECT, autocommit=True) as admin:
        admin.execute(f"CREATE ROLE {ROLE} NOLOGIN")
    try:
        with database("t5f") as f_name, database("t5n") as n_name:
            fu, nu = urls(f_name), urls(n_name)
            schema(fu["straight"], forced=True)
            schema(nu["straight"], forced=False)
            for route in ("straight", "pgbouncer"):
                ok &= counted(fu[route], True, route)
                ok &= counted(nu[route], False, route)
                ok &= two_orgs(fu[route], route + ", forced")
                cost({"forced": fu[route], "none": nu[route]}, route)
            with psycopg.connect(fu["straight"], autocommit=True) as c:
                c.execute(f"REASSIGN OWNED BY {ROLE} TO postgres")
                c.execute(f"DROP OWNED BY {ROLE}")
            with psycopg.connect(nu["straight"], autocommit=True) as c:
                c.execute(f"DROP OWNED BY {ROLE}")
    finally:
        with psycopg.connect(DIRECT, autocommit=True) as admin:
            admin.execute(f"DROP ROLE IF EXISTS {ROLE}")
    say(T, "all", ok)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
