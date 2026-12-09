# SPDX-License-Identifier: Apache-2.0
"""T9 (plan section 4; E3's charter): 100,000 generated events hashed both ways over the stored
bytes.

Every event kind the two chains write (the writer pins' `kinds`: 62 of the engine's, 27 of
the registry's), each payload built from its pinned key paths (`a.b`, `a.*`, `a.*.c`, a `*` an
array or an object at random) with the pinned values where the pin lists them, and otherwise
a value of every shape JSON carries: text of every class (ASCII, Latin-1, the BMP, astral
characters, combining marks, right-to-left, the separators U+2028 and U+2029, every control
character but NUL, which canonical JSON escapes, and the chain's own separator U+001F inside a
payload), integers past 2**53 and negative, floats (tiny, huge, negative zero), true, false,
null, empty objects and arrays. Subjects are ids, `ns/name@version` and non-ASCII text; times
the ISO form the code stamps. Payloads are made canonical by `mendari.core.canonical`, and
chained by the engine's own `_hashed` (`core/audit/_chain.py`).

They are written to the real `audit_events` (by `AuditStore(..., migrate=True)`) on Postgres,
straight and through PgBouncer, and on SQLite, and read back. Then, on every row read back:

1. Python's hash (`_chain_hash` over the stored fields) equals the stored hash, on both
   databases, and the stored rows of the two databases are equal byte for byte;
2. on Postgres, the hash in SQL as T6's statement makes it
   (`encode(sha256(convert_to(prev_hash || chr(31) || decision_id || chr(31) || event ||
   chr(31) || payload || chr(31) || created_at, 'UTF8')), 'hex')`) equals the stored hash;
3. the same chained from the start in SQL alone (a recursive `WITH` over `seq`, each row's
   `prev` the hash SQL made for the row before), so that nothing Python made is used.

SQLite has no SHA-256 in SQL: the second and third are Postgres's alone.
"""

from __future__ import annotations

import copy
import json
import os
import random
import shutil
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

import psycopg
from common import ROOT, database, say, urls

T = "T9"
N = int(os.environ.get("T9_EVENTS", "100000"))
for _name in [n for n in os.environ if n.startswith("MENDARI_")]:
    del os.environ[_name]

TEXTS = [
    "", "plain ascii", "café crème", "日本語のテキスト", "😀🧬🩺 astral", "é combining",
    "עברית ومرحبا", "line sep para", "tab\tnew\nline\r", "".join(map(chr, range(1, 32))),
    "unit\x1fseparator", "quote \" backslash \\ slash /", " nbsp﻿bom", "\U0010fffd",
    "a" * 3000,
]
NUMBERS = [0, -1, 1, 2**53, 2**53 + 1, -(2**63), 10**30, 1.5, -0.0, 1e-7, 6.02e23, 0.1 + 0.2]
OTHER = [True, False, None, {}, []]


def leaf(rnd: random.Random) -> Any:
    pick = rnd.random()
    if pick < 0.5:
        return rnd.choice(TEXTS) + (str(rnd.getrandbits(16)) if rnd.random() < 0.5 else "")
    if pick < 0.8:
        return rnd.choice(NUMBERS)
    # a fresh copy: a shared `{}` filled by a later path would make a payload hold itself
    return copy.deepcopy(rnd.choice(OTHER))


def build(paths: list[str], values: dict[str, list[Any]], rnd: random.Random) -> dict[str, Any]:
    """A payload with each pinned key path, pinned values where given."""
    tree: dict[str, Any] = {}
    for path in sorted(paths, key=lambda p: p.count(".")):
        parts = path.split(".")
        _place(tree, parts, values.get(path), rnd)
    return tree


def _place(node: Any, parts: list[str], pinned: list[Any] | None, rnd: random.Random) -> None:
    key, rest = parts[0], parts[1:]
    if key == "*":
        return  # a container's members are made by its parent
    if not rest:
        if key not in node or not isinstance(node[key], (dict, list)):
            node[key] = rnd.choice(pinned) if pinned else leaf(rnd)
        return
    if rest[0] == "*":
        child = node.get(key)
        if not isinstance(child, (dict, list)):
            if rnd.random() < 0.5:
                child = [{} for _ in range(rnd.randint(0, 3))]
            else:
                child = {f"k{n}-{rnd.choice(TEXTS)[:8]}": {} for n in range(rnd.randint(0, 3))}
            node[key] = child
        members = child if isinstance(child, list) else list(child.values())
        for n, member in enumerate(members):
            if len(rest) == 1:
                value = rnd.choice(pinned) if pinned else leaf(rnd)
                if isinstance(child, list):
                    child[n] = value
                else:
                    child[list(child)[n]] = value
            elif isinstance(member, dict):
                _place(member, rest[1:], pinned, rnd)
        return
    child = node.get(key)
    if not isinstance(child, dict):
        child = node[key] = {}
    _place(child, rest, pinned, rnd)


def events(n: int) -> list[tuple[str, str, Any]]:
    rnd = random.Random(39)
    kinds: list[tuple[str, list[str], dict[str, list[Any]]]] = []
    for pin in ("mendari-engine-3.json", "mendari-registry-2.json"):
        d = json.loads((ROOT / "tests/pins" / pin).read_text())
        for kind, paths in d["kinds"].items():
            kinds.append((kind, paths, d["values"].get(kind, {})))
    out = []
    for i in range(n):
        kind, paths, values = kinds[i % len(kinds)]
        subject = rnd.choice([f"d-{rnd.getrandbits(64):016x}", f"ns{i % 7}/agent-{i % 11}@1.{i % 5}",
                              f"org-{rnd.choice(TEXTS)[:6]}-{i}"]).replace("\x1f", "_")
        payload = build(paths, values, rnd)
        payload.setdefault("org", f"org{i % 4}")
        out.append((subject, kind, payload))
    return out


def chain(entries: list[tuple[str, str, Any]]) -> list[tuple[str, str, str, str, str, str]]:
    from mendari.core.audit._chain import _linked

    rows: list[tuple[str, str, str, str, str, str]] = []
    head = None
    for start in range(0, len(entries), 500):
        at = f"2026-12-08T{(start // 3600) % 24:02d}:{(start // 60) % 60:02d}:{start % 60:02d}.{start % 1000:03d}+00:00"
        part = _linked(entries[start:start + 500], head, at)
        head = part[-1][5]
        rows.extend(part)
    return rows


COLUMNS = "decision_id, event, payload, created_at, prev_hash, hash, writer"
SQL_ONE = ("SELECT count(*) FILTER (WHERE encode(sha256(convert_to(prev_hash || chr(31) || "
           "decision_id || chr(31) || event || chr(31) || payload || chr(31) || created_at, "
           "'UTF8')), 'hex') <> hash) FROM audit_events")
SQL_CHAIN = (
    "WITH RECURSIVE r (seq, h) AS ("
    " (SELECT seq, encode(sha256(convert_to(%s || chr(31) || decision_id || chr(31) || event || "
    "chr(31) || payload || chr(31) || created_at, 'UTF8')), 'hex') FROM audit_events "
    "ORDER BY seq LIMIT 1)"
    " UNION ALL"
    " SELECT e.seq, encode(sha256(convert_to(r.h || chr(31) || e.decision_id || chr(31) || "
    "e.event || chr(31) || e.payload || chr(31) || e.created_at, 'UTF8')), 'hex') "
    "FROM r JOIN LATERAL (SELECT * FROM audit_events a WHERE a.seq > r.seq ORDER BY a.seq LIMIT 1) "
    "e ON TRUE) "
    "SELECT count(*), count(*) FILTER (WHERE r.h <> a.hash) FROM r JOIN audit_events a USING (seq)"
)


def python_check(rows: list[tuple]) -> int:
    from mendari.core.audit._chain import GENESIS, _chain_hash

    bad, prev = 0, GENESIS
    for subject, kind, payload, at, prev_hash, digest in rows:
        if prev_hash != prev or _chain_hash(prev_hash, subject, kind, payload, at) != digest:
            bad += 1
        prev = digest
    return bad


def main() -> int:
    from mendari.core.audit import AuditStore
    from mendari.core.audit._chain import GENESIS

    made = chain(events(N))
    say(T, "generated", None, events=len(made), kinds=len({r[1] for r in made}),
        payload_bytes_max=max(len(r[2].encode()) for r in made),
        non_ascii_payloads=sum(1 for r in made if not r[2].isascii()),
        escaped_non_ascii_payloads=sum(1 for r in made if "\\u" in r[2]),
        non_ascii_subjects=sum(1 for r in made if not r[0].isascii()))
    ok = True
    work = Path(tempfile.mkdtemp(prefix="e3trials-t9-"))
    try:
        path = work / "engine.db"
        AuditStore(path, migrate=True).close()
        with sqlite3.connect(path) as s:
            s.executemany(f"INSERT INTO audit_events ({COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, 3)", made)
        with sqlite3.connect(path) as s:
            back_sqlite = s.execute("SELECT decision_id, event, payload, created_at, prev_hash, hash "
                                    "FROM audit_events ORDER BY seq").fetchall()
        bad = python_check(back_sqlite)
        same = back_sqlite == [tuple(r) for r in made]
        ok &= bad == 0 and same
        say(T, "sqlite: Python's hash over the rows read back", bad == 0 and same,
            rows=len(back_sqlite), mismatched=bad, equal_to_what_was_hashed=same)
        with database("t9") as name:
            for route, url in urls(name).items():
                AuditStore(url, migrate=True).close()
                with psycopg.connect(url, autocommit=True) as c:
                    c.execute("TRUNCATE audit_events")
                    with c.cursor() as cur:
                        with c.transaction():
                            cur.executemany(f"INSERT INTO audit_events ({COLUMNS}) VALUES "
                                            "(%s, %s, %s, %s, %s, %s, 3)", made)
                    back = [tuple(r) for r in c.execute(
                        "SELECT decision_id, event, payload, created_at, prev_hash, hash FROM "
                        "audit_events ORDER BY seq").fetchall()]
                    bad = python_check(back)
                    same_as_sqlite = back == back_sqlite
                    one = c.execute(SQL_ONE).fetchone()[0]
                    c.execute("SET statement_timeout = 0")
                    rows, chained_bad = c.execute(SQL_CHAIN, (GENESIS,)).fetchone()
                good = bad == 0 and same_as_sqlite and one == 0 and chained_bad == 0 and rows == N
                ok &= good
                say(T, f"{route}: every hash, both ways, over the rows read back", good,
                    rows=len(back), python_mismatched=bad, equal_to_sqlites=same_as_sqlite,
                    sql_row_hash_mismatched=one, sql_chain_rows=rows,
                    sql_chain_mismatched=chained_bad)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    say(T, "all", ok)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
