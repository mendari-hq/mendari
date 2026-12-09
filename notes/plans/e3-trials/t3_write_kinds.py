# SPDX-License-Identifier: Apache-2.0
"""T3 (plan section 4): `Update` and `Delete` in one `WITH`, beside inserts and the chained insert.

Every case runs three ways, on the stores' real schemas (made by `AuditStore` and
`RegistryStore` with `migrate=True`, unique indexes and the writer triggers in place): its
writes as one data-modifying `WITH` on Postgres, the same statements one by one on Postgres,
and one by one on SQLite (as the plan's SQLite write runs them, in order, in process). Each
case seeds its rows and runs inside a transaction rolled back after its tables are read, so
every case starts from the same rows; tables are compared without `seq` (an identity column
advances across rollbacks), the chained rows in `seq` order.

1. **The kinds**: an `Update` (the plan's `UPDATE ... FROM (VALUES ...)` form) and a `Delete`
   (`DELETE ... WHERE key IN (VALUES ...)`) beside inserts and the chained insert.
2. **One row changed twice in one `WITH`** on Postgres: two updates, an insert and an update
   of the same new key, a delete and an insert of one key, an update and a delete of one row,
   and an update whose predicate (not a key) matches a row another write inserts.
3. **The eight same-table sites of plan section 1.2**, each as the site writes it: rows keyed
   apart (an old row's id updated, a fresh id inserted), with the table's unique indexes.
4. **The guard** (plan sections 2.2 and 2.9): a guarded insert writes nothing when the guard's
   update finds no row, while an unconditioned upsert (the usage rows) still writes, on both
   databases (SQLite: the guard first, its count read); a guard of two rows conditioned by its
   count; and the allowance, a guard whose predicate reads the table of a write it conditions.

Run each case 200 times with random ids for the same-table sites (`REPEAT`).
"""

from __future__ import annotations

import json
import os
import random
import shutil
import sqlite3
import tempfile
import uuid
from pathlib import Path
from typing import Any

import psycopg
from common import ROOT, database, say, urls

T = "T3"
REPEAT = 200
for _name in [n for n in os.environ if n.startswith("MENDARI_")]:
    del os.environ[_name]

PINS = {
    "engine": json.loads((ROOT / "tests/pins/mendari-engine-3.json").read_text())["schema"],
    "registry": json.loads((ROOT / "tests/pins/mendari-registry-2.json").read_text())["schema"],
}
WRITER = {"engine": 3, "registry": 2}
SCRATCH = [
    "CREATE TABLE idem_keys (id TEXT PRIMARY KEY, generation INTEGER NOT NULL, state TEXT NOT NULL)",
    "CREATE TABLE idem_parts (key_id TEXT NOT NULL, n INTEGER NOT NULL, generation INTEGER "
    "NOT NULL, state TEXT NOT NULL, PRIMARY KEY (key_id, n))",
    "CREATE TABLE effects (id TEXT PRIMARY KEY, key_id TEXT NOT NULL)",
    "CREATE TABLE usage (k TEXT PRIMARY KEY, calls INTEGER NOT NULL)",
]


def row(store: str, table: str, **given: Any) -> tuple[str, dict[str, Any]]:
    """A row of `table` with every NOT NULL column filled (pinned schema), `given` over it."""
    values: dict[str, Any] = {}
    for name, kind, notnull, _default, pk in PINS[store]["columns"][table]:
        if name == "seq":
            continue
        if notnull or pk:
            values[name] = {"INTEGER": 0, "REAL": 0.0, "BLOB": b"x"}.get(kind, f"{name}-x")
    values.update(given)
    return table, values


def ins(table: str, values: dict[str, Any]) -> tuple[str, list[Any]]:
    cols = list(values)
    return (f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
            [values[c] for c in cols])


def chained(store: str, n: int) -> tuple[str, list[Any]]:
    table = "audit_events" if store == "engine" else "hub_events"
    subject = "decision_id" if store == "engine" else "subject"
    rows, params = [], []
    for i in range(n):
        rows.append("(?, ?, ?, ?, ?, ?, ?)")
        params += [f"s{i}", f"kind.{i}", "{}", "2026-12-08T00:00:00.000+00:00",
                   uuid.uuid4().hex, uuid.uuid4().hex, WRITER[store]]
    return (f"INSERT INTO {table} ({subject}, event, payload, created_at, prev_hash, hash, "
            f"writer) VALUES {', '.join(rows)}", params)


def pg(sql: str) -> str:
    return sql.replace("?", "%s")


def dump(run: Any, table: str, store: str) -> list[tuple]:
    cols = [c[0] for c in PINS.get(store, {"columns": {}})["columns"].get(table, [])]
    has_seq = "seq" in cols
    rows = run(f"SELECT * FROM {table}" + (" ORDER BY seq" if has_seq else ""))
    out = []
    for r in rows:
        r = dict(r)
        r.pop("seq", None)
        out.append(tuple(sorted((k, bytes(v) if isinstance(v, (memoryview, bytearray)) else v)
                                for k, v in r.items())))
    return out if has_seq else sorted(out, key=repr)


def pg_rows(c: psycopg.Connection, q: str) -> list[dict[str, Any]]:
    cur = c.execute(q)
    names = [d.name for d in cur.description]
    return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]


class Places:
    """The databases a case runs on: a Postgres per store and a fresh SQLite file per store."""

    def __init__(self, pg_urls: dict[str, str], sqlite_files: dict[str, Path]) -> None:
        self.pg_urls, self.sqlite_files = pg_urls, sqlite_files


def run_pg(url: str, seeds, writes, tables, store, *, with_: bool, guard=None) -> Any:
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("BEGIN")
        try:
            for t, v in seeds:
                s, p = ins(t, v)
                c.execute(pg(s), p)
            if with_:
                names = [f"w{i}" for i in range(len(writes))]
                parts = []
                params: list[Any] = []
                for name, (s, p) in zip(names, writes, strict=True):
                    parts.append(f"{name} AS ({pg(s)} RETURNING 1)")
                    params += p
                counts = ", ".join(f"(SELECT count(*) FROM {n})" for n in names)
                got = c.execute(f"WITH {', '.join(parts)} SELECT {counts}", params).fetchone()
                counts_seen = list(got)
            else:
                counts_seen = [c.execute(pg(s), p).rowcount for s, p in writes]
            state = {t: dump(lambda q: pg_rows(c, q), t, store) for t in tables}
            return {"counts": counts_seen, "state": state}
        except psycopg.Error as e:
            return {"error": [type(e).__name__, e.sqlstate, str(e).splitlines()[0][:160]]}
        finally:
            c.execute("ROLLBACK")


def run_sqlite(path: Path, seeds, writes, tables, store) -> Any:
    db = sqlite3.connect(path, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("BEGIN IMMEDIATE")
    try:
        for t, v in seeds:
            db.execute(*ins(t, v))
        counts = [db.execute(s, p).rowcount for s, p in writes]
        state = {t: dump(lambda q: [dict(r) for r in db.execute(q).fetchall()], t, store)
                 for t in tables}
        return {"counts": counts, "state": state}
    except sqlite3.Error as e:
        return {"error": [type(e).__name__, str(e)[:160]]}
    finally:
        db.execute("ROLLBACK")
        db.close()


def compare(places: Places, route: str, name: str, store: str, seeds, writes, tables,
            *, expect_equal: bool = True, quiet: bool = False) -> bool:
    url = places.pg_urls[store][route]
    w = run_pg(url, seeds, writes, tables, store, with_=True)
    s = run_pg(url, seeds, writes, tables, store, with_=False)
    q = run_sqlite(places.sqlite_files[store], seeds, writes, tables, store)
    equal = "error" not in w and w == s == q
    if not quiet:
        say(T, f"{route}: {name}", equal == expect_equal, all_three_equal=equal,
            pg_with=w if not equal else {"counts": w.get("counts")},
            pg_one_by_one=s if not equal else None, sqlite=q if not equal else None)
    return equal == expect_equal


# ---- 1 and 3: the kinds, and the eight same-table sites ----

def kinds_case() -> tuple:
    seeds = [row("engine", "api_keys", id="k1", key_sha256="h1", revoked_at=None),
             row("engine", "api_keys", id="k2", key_sha256="h2", revoked_at=None),
             row("engine", "feedback", id="f1"), row("engine", "feedback", id="f2")]
    writes = [
        ins(*row("engine", "decisions", id="d1")),
        # `AS v(id, at, by)`, a column list on the alias, is a syntax error on SQLite (3.50.4 here)
        # (the first run of this trial): `column1`.. name a VALUES list's columns on both.
        ("UPDATE api_keys SET revoked_at = v.column2, revoked_by = v.column3 FROM (VALUES "
         "(?, ?, ?), (?, ?, ?)) AS v WHERE api_keys.id = v.column1 AND api_keys.revoked_at IS NULL",
         ["k1", "t1", "u1", "k2", "t1", "u1"]),
        ("DELETE FROM feedback WHERE id IN (VALUES (?), (?))", ["f1", "f2"]),
        chained("engine", 2),
    ]
    return seeds, writes, ["decisions", "api_keys", "feedback", "audit_events"]


def same_table_cases(r: random.Random) -> list[tuple]:
    a, b = (f"x{r.getrandbits(40):x}" for _ in range(2))
    c, d = (f"y{r.getrandbits(40):x}" for _ in range(2))
    return [
        ("promote (store_promotions)", "engine",
         [row("engine", "store_promotions", id=a, retired_at=None)],
         [("UPDATE store_promotions SET retired_at = ?, retired_by = ? WHERE id = ?",
           ["t", "u", a]),
          ins(*row("engine", "store_promotions", id=b)), chained("engine", 2)],
         ["store_promotions", "audit_events"]),
        ("record_feedback (feedback)", "engine",
         [row("engine", "feedback", id=a)],
         [ins(*row("engine", "feedback", id=b)),
          ("UPDATE feedback SET superseded_by = ? WHERE id = ?", [b, a]), chained("engine", 1)],
         ["feedback", "audit_events"]),
        ("rotate_api_key (api_keys)", "engine",
         [row("engine", "api_keys", id=a, key_sha256=c)],
         [ins(*row("engine", "api_keys", id=b, key_sha256=d)),
          ("UPDATE api_keys SET expires_at = ?, replaced_by = ? WHERE id = ?", ["t", b, a]),
          chained("engine", 2)],
         ["api_keys", "audit_events"]),
        ("assign (written_assignments)", "engine",
         [row("engine", "written_assignments", id=a, round_id="r", item_id="i", user_id="u1"),
          row("engine", "written_assignments", id=c, round_id="r", item_id="j", user_id="u1")],
         [(f"UPDATE written_assignments SET ended_at = ? WHERE id IN (?, ?)", ["t", a, c]),
          ins(*row("engine", "written_assignments", id=b, round_id="r", item_id="i",
                   user_id="u2")),
          ins(*row("engine", "written_assignments", id=d, round_id="r", item_id="j",
                   user_id="u2")),
          chained("engine", 1)],
         ["written_assignments", "audit_events"]),
        ("publish_evaluation (hub_evaluations)", "registry",
         [row("registry", "hub_evaluations", id=a, status="published")],
         [ins(*row("registry", "hub_evaluations", id=b, status="published")),
          ("UPDATE hub_evaluations SET status = 'superseded' WHERE id = ?", [a]),
          chained("registry", 2)],
         ["hub_evaluations", "hub_events"]),
        ("request_ticket and withdraw_ticket (hub_site_nonces)", "registry",
         [row("registry", "hub_site_nonces", site="s", nonce=a, created_at="2026-01-01"),
          row("registry", "hub_site_nonces", site="s", nonce=c, created_at="2026-12-08")],
         [("DELETE FROM hub_site_nonces WHERE created_at < ?", ["2026-12-01"]),
          ins(*row("registry", "hub_site_nonces", site="s", nonce=b, created_at="2026-12-08")),
          chained("registry", 2)],
         ["hub_site_nonces", "hub_events"]),
        ("add_part (store_upload_parts), as an upsert of its one key", "engine",
         [row("engine", "store_upload_parts", upload_id=a, n=0, data=b"old")],
         [("INSERT INTO store_upload_parts (upload_id, n, data) VALUES (?, ?, ?) "
           "ON CONFLICT (upload_id, n) DO UPDATE SET data = excluded.data", [a, 0, b"new"])],
         ["store_upload_parts"]),
    ]


TRAPS = [
    ("two updates of one row", "engine",
     [row("engine", "api_keys", id="k1", key_sha256="h1")],
     [("UPDATE api_keys SET name = 'first' WHERE id = 'k1'", []),
      ("UPDATE api_keys SET name = 'second' WHERE id = 'k1'", [])], ["api_keys"]),
    ("an insert and an update of the same new key", "engine", [],
     [ins(*row("engine", "feedback", id="f9", rating="up")),
      ("UPDATE feedback SET rating = 'down' WHERE id = 'f9'", [])], ["feedback"]),
    ("a delete and an insert of one key (add_part as it is written today)", "engine",
     [row("engine", "store_upload_parts", upload_id="u", n=0, data=b"old")],
     [("DELETE FROM store_upload_parts WHERE upload_id = 'u' AND n = 0", []),
      ins(*row("engine", "store_upload_parts", upload_id="u", n=0, data=b"new"))],
     ["store_upload_parts"]),
    ("an update and a delete of one row", "engine",
     [row("engine", "feedback", id="f1", rating="up")],
     [("UPDATE feedback SET rating = 'down' WHERE id = 'f1'", []),
      ("DELETE FROM feedback WHERE id = 'f1'", [])], ["feedback"]),
    ("an update by a predicate that matches a row another write inserts", "engine",
     [row("engine", "written_assignments", id="a1", round_id="r1")],
     [ins(*row("engine", "written_assignments", id="a2", round_id="r1")),
      ("UPDATE written_assignments SET ended_at = 't' WHERE round_id = 'r1'", [])],
     ["written_assignments"]),
]


# ---- 4: the guard ----

def guard_pg(url: str, *, generation: int, rows: int, allowance: bool) -> Any:
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("BEGIN")
        try:
            c.execute("INSERT INTO idem_keys VALUES ('k', 2, 'partial')")
            c.execute("INSERT INTO idem_parts VALUES ('k', 0, 2, 'reserved'), ('k', 1, 2, 'reserved')")
            c.execute("INSERT INTO usage VALUES ('day', 5)")
            if allowance:
                # the guard's predicate reads idem_keys, a table a write it conditions changes
                sql = (
                    "WITH g AS (UPDATE idem_parts SET state = 'committed' WHERE key_id = 'k' "
                    f"AND n < {rows} AND state = 'reserved' AND EXISTS (SELECT 1 FROM idem_keys "
                    f"WHERE id = 'k' AND generation = {generation} AND state = 'partial') "
                    "RETURNING 1), "
                    "p AS (UPDATE idem_keys SET state = 'committed' WHERE id = 'k' AND "
                    f"(SELECT count(*) FROM g) = {rows} RETURNING generation, state), "
                    "w AS (INSERT INTO effects SELECT 'e', 'k' WHERE "
                    f"(SELECT count(*) FROM g) = {rows} RETURNING 1), "
                    "u AS (INSERT INTO usage VALUES ('day', 1) ON CONFLICT (k) DO UPDATE SET "
                    "calls = usage.calls + excluded.calls RETURNING 1) "
                    "SELECT (SELECT count(*) FROM g), (SELECT count(*) FROM p), "
                    "(SELECT count(*) FROM w), (SELECT count(*) FROM u)"
                )
            else:
                sql = (
                    "WITH g AS (UPDATE idem_parts SET state = 'committed' WHERE key_id = 'k' "
                    f"AND n < {rows} AND generation = {generation} AND state = 'reserved' "
                    "RETURNING 1), "
                    "w AS (INSERT INTO effects SELECT 'e', 'k' WHERE "
                    f"(SELECT count(*) FROM g) = {rows} RETURNING 1), "
                    "u AS (INSERT INTO usage VALUES ('day', 1) ON CONFLICT (k) DO UPDATE SET "
                    "calls = usage.calls + excluded.calls RETURNING 1) "
                    "SELECT (SELECT count(*) FROM g), 0, (SELECT count(*) FROM w), "
                    "(SELECT count(*) FROM u)"
                )
            counts = list(c.execute(sql).fetchone())
            state = {
                "parts": c.execute("SELECT n, state FROM idem_parts ORDER BY n").fetchall(),
                "key": c.execute("SELECT generation, state FROM idem_keys").fetchall(),
                "effects": c.execute("SELECT count(*) FROM effects").fetchone()[0],
                "usage": c.execute("SELECT calls FROM usage").fetchone()[0],
            }
            return {"counts": counts, "state": state}
        finally:
            c.execute("ROLLBACK")


def guard_sqlite(path: Path, *, generation: int, rows: int, allowance: bool) -> Any:
    db = sqlite3.connect(path, isolation_level=None)
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute("INSERT INTO idem_keys VALUES ('k', 2, 'partial')")
        db.execute("INSERT INTO idem_parts VALUES ('k', 0, 2, 'reserved'), ('k', 1, 2, 'reserved')")
        db.execute("INSERT INTO usage VALUES ('day', 5)")
        if allowance:
            g = db.execute(
                "UPDATE idem_parts SET state = 'committed' WHERE key_id = 'k' "
                f"AND n < {rows} AND state = 'reserved' AND EXISTS (SELECT 1 FROM idem_keys "
                f"WHERE id = 'k' AND generation = {generation} AND state = 'partial')"
            ).rowcount
        else:
            g = db.execute(
                "UPDATE idem_parts SET state = 'committed' WHERE key_id = 'k' "
                f"AND n < {rows} AND generation = {generation} AND state = 'reserved'"
            ).rowcount
        p = w = 0
        if g == rows:  # the guard's count read in process: the conditioned writes run
            if allowance:
                p = db.execute("UPDATE idem_keys SET state = 'committed' WHERE id = 'k'").rowcount
            w = db.execute("INSERT INTO effects VALUES ('e', 'k')").rowcount
        u = db.execute(
            "INSERT INTO usage VALUES ('day', 1) ON CONFLICT (k) DO UPDATE SET "
            "calls = usage.calls + excluded.calls"
        ).rowcount
        state = {
            "parts": [tuple(r) for r in db.execute("SELECT n, state FROM idem_parts ORDER BY n")],
            "key": [tuple(r) for r in db.execute("SELECT generation, state FROM idem_keys")],
            "effects": db.execute("SELECT count(*) FROM effects").fetchone()[0],
            "usage": db.execute("SELECT calls FROM usage").fetchone()[0],
        }
        return {"counts": [g, p, w, u], "state": state}
    finally:
        db.execute("ROLLBACK")
        db.close()


def normal(x: Any) -> Any:
    return json.loads(json.dumps(x, default=list))


def alias_form_on_sqlite() -> None:
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE t (id TEXT PRIMARY KEY, v TEXT)")
    for form in ("UPDATE t SET v = x.v FROM (VALUES ('a', 'b')) AS x(id, v) WHERE t.id = x.id",
                 "UPDATE t SET v = x.column2 FROM (VALUES ('a', 'b')) AS x WHERE t.id = x.column1"):
        try:
            db.execute(form)
            said = "runs"
        except sqlite3.Error as e:
            said = f"{type(e).__name__}: {e}"
        say(T, "sqlite: UPDATE ... FROM (VALUES ...)", None, form=form, sqlite=sqlite3.sqlite_version,
            result=said)


def main() -> int:
    ok_all = True
    alias_form_on_sqlite()
    work = Path(tempfile.mkdtemp(prefix="e3trials-t3-"))
    try:
        from mendari.core.audit import AuditStore
        from mendari.hub.registry import RegistryStore

        sqlite_files = {"engine": work / "engine.db", "registry": work / "registry.db"}
        AuditStore(sqlite_files["engine"], migrate=True).close()
        RegistryStore(sqlite_files["registry"], migrate=True).close()
        sqlite_files["scratch"] = work / "scratch.db"
        with sqlite3.connect(sqlite_files["scratch"]) as s:
            for stmt in SCRATCH:
                s.execute(stmt)
        with database("t3e") as eng, database("t3r") as reg, database("t3s") as scr:
            pg_urls = {"engine": urls(eng), "registry": urls(reg), "scratch": urls(scr)}
            AuditStore(pg_urls["engine"]["straight"], migrate=True).close()
            RegistryStore(pg_urls["registry"]["straight"], migrate=True).close()
            with psycopg.connect(pg_urls["scratch"]["straight"], autocommit=True) as c:
                for stmt in SCRATCH:
                    c.execute(stmt)
            places = Places(pg_urls, sqlite_files)
            for route in ("straight", "pgbouncer"):
                seeds, writes, tables = kinds_case()
                ok_all &= compare(places, route, "1. update (FROM VALUES) and delete (IN VALUES) "
                                  "beside inserts and the chained insert", "engine", seeds,
                                  writes, tables)
                for name, store, seeds, writes, tables in TRAPS:
                    w = run_pg(pg_urls[store][route], seeds, writes, tables, store, with_=True)
                    q = run_sqlite(sqlite_files[store], seeds, writes, tables, store)
                    say(T, f"{route}: 2. {name}", None, pg_with=w, sqlite_one_by_one=q,
                        agree=normal(w) == normal(q))
                r = random.Random(38)
                tally: dict[str, int] = {}
                for _ in range(REPEAT):
                    for name, store, seeds, writes, tables in same_table_cases(r):
                        good = compare(places, route, name, store, seeds, writes, tables,
                                       quiet=True)
                        tally[name] = tally.get(name, 0) + (1 if good else 0)
                for name, store, seeds, writes, tables in same_table_cases(r):
                    good = compare(places, route, f"3. {name} (shown once)", store, seeds,
                                   writes, tables)
                for name, n in tally.items():
                    ok = n == REPEAT
                    ok_all &= ok
                    say(T, f"{route}: 3. {name}", ok, agreed=n, of=REPEAT)
                for label, generation, rows, allowance in (
                    ("guard finds its row", 2, 1, False),
                    ("guard finds no row (a stale generation)", 1, 1, False),
                    ("guard of two rows, both found", 2, 2, False),
                    ("allowance: guard reads the parent a conditioned write changes", 2, 2, True),
                    ("allowance, a stale generation", 1, 2, True),
                ):
                    a = guard_pg(pg_urls["scratch"][route], generation=generation, rows=rows,
                                 allowance=allowance)
                    b = guard_sqlite(sqlite_files["scratch"], generation=generation, rows=rows,
                                     allowance=allowance)
                    ok = normal(a) == normal(b)
                    ok_all &= ok
                    say(T, f"{route}: 4. {label}", ok, postgres=a, sqlite=b)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    say(T, "all", ok_all)
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(main())
