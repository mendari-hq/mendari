# SPDX-License-Identifier: Apache-2.0
"""T4 (plan section 4, section 2.6): bytes before the lock.

A model of the two stores' tables (`store_files`, `store_versions`; `hub_archives`,
`hub_versions`, `hub_deletions`) and a chain, on Postgres, straight and through PgBouncer; the
pools as the plan sizes them (`writers` 2, `unchained` 2, `counters` 2, `readers` 4).

Part A, the agent store: 100 version uploads of 1 to 32 MiB (sizes cycling 1, 2, 4, 8, 16, 32
MiB; one in five reusing an earlier upload's blob), four uploaders at once, a purge of
unreferenced blobs every second under the chain's lock, two ways:

- **today**: the blob inserted inside the exclusive session, after the lock;
- **before**: the blob written first in an unchained transaction (`ON CONFLICT DO NOTHING`),
  then the exclusive session's opening reads which of its hashes are present; one missing (a
  purge between) rolls back, writes it again outside the lock and tries once more; a second
  miss is busy. Every tenth upload (n % 10 == 7, never a reused blob) waits 1.2 s between its blob and its session, so that a
  purge certainly runs in between (the retry path, forced).

For each: no version names a missing blob after; retries counted; the lock's hold per upload
from server stamps (`clock_timestamp()` after the lock, and in the write's last statement);
and the p99 of two counters' one-row upserts and four readers' keyed reads during the uploads,
against a window with no upload.

Part B, refusals and races (`before` only): an over-quota organization's refused uploads leave
no bytes; a refused publish leaves no archive; a deleted version republished leaves its archive
deleted; a refused publish against a concurrent publish of the same archive, forced in both
orders; a republish slipping past the reader check after a takedown; `purge-archives` against
a publish of the archive it removes, both orders. After each: no version without its archive,
no taken-down bytes left.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from collections.abc import Callable
from typing import Any

import psycopg
from common import database, say, summary, urls
from psycopg_pool import ConnectionPool

T = "T4"
KEY = 3838
MiB = 1 << 20
SIZES = [1, 2, 4, 8, 16, 32]
UPLOADS = int(os.environ.get("T4_UPLOADS", "100"))

SCHEMA = [
    "CREATE TABLE store_files (sha256 text PRIMARY KEY, size bigint NOT NULL, data bytea NOT NULL)",
    "CREATE TABLE store_versions (id text PRIMARY KEY, org text NOT NULL, files text[] NOT NULL)",
    "CREATE TABLE chain (seq bigint GENERATED ALWAYS AS IDENTITY, subject text, kind text)",
    "CREATE TABLE counters (k text PRIMARY KEY, n bigint NOT NULL)",
    "CREATE TABLE items (id text PRIMARY KEY, v text)",
    "INSERT INTO items SELECT 'i' || g, md5(g::text) FROM generate_series(1, 1000) g",
    "INSERT INTO counters SELECT 'c' || g, 0 FROM generate_series(1, 2) g",
    "CREATE TABLE hub_archives (archive_sha256 text PRIMARY KEY, data bytea NOT NULL)",
    "CREATE TABLE hub_versions (namespace text, name text, version text, archive_sha256 text "
    "NOT NULL, PRIMARY KEY (namespace, name, version))",
    "CREATE TABLE hub_deletions (namespace text, name text, version text, "
    "PRIMARY KEY (namespace, name, version))",
]


class Busy(Exception):
    pass


def opening(conn: psycopg.Connection, reads: list[tuple[str, tuple]]) -> tuple[float, list]:
    """The pipelined opening (T1): granted, and each read's rows."""
    with conn.pipeline():
        conn.execute("BEGIN")
        conn.execute("SET LOCAL lock_timeout = '30s'")
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (KEY,))
        g = conn.execute("SELECT extract(epoch FROM clock_timestamp())::float8")
        cursors = []
        for sql, params in reads:
            cur = conn.cursor()
            cur.execute(sql, params)
            cursors.append(cur)
    return g.fetchone()[0], [c.fetchall() for c in cursors]


def finish(conn: psycopg.Connection, sql: str, params: tuple) -> float:
    """The write and COMMIT, one pipeline: the server's time at the write's end."""
    with conn.pipeline():
        cur = conn.execute(sql, params)
        conn.execute("COMMIT")
    return cur.fetchone()[0]


WRITE_VERSION = (
    "WITH v AS (INSERT INTO store_versions VALUES (%s, %s, %s) RETURNING 1), "
    "e AS (INSERT INTO chain (subject, kind) VALUES (%s, 'version.added') RETURNING 1) "
    "SELECT extract(epoch FROM clock_timestamp())::float8 FROM v, e"
)


def blob(n: int) -> tuple[str, bytes]:
    data = os.urandom(SIZES[n % len(SIZES)] * MiB)
    return hashlib.sha256(data).hexdigest(), data


def upload_today(writers: ConnectionPool, vid: str, sha: str, data: bytes) -> dict[str, Any]:
    with writers.connection() as conn:
        granted, _ = opening(conn, [("SELECT count(*) FROM store_versions WHERE org = %s",
                                     ("org1",))])
        conn.execute("INSERT INTO store_files VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                     (sha, len(data), data))
        ended = finish(conn, WRITE_VERSION, (vid, "org1", [sha], vid))
    return {"held_ms": (ended - granted) * 1000, "retries": 0}


def upload_before(writers: ConnectionPool, unchained: ConnectionPool, vid: str, sha: str,
                  data: bytes, pause: float) -> dict[str, Any]:
    def write_blob() -> None:
        with unchained.connection() as conn:  # autocommit: one statement and its commit
            conn.execute("INSERT INTO store_files VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                         (sha, len(data), data))
    write_blob()
    retries = 0
    if pause:
        time.sleep(pause)
    for tried in range(2):
        with writers.connection() as conn:
            granted, (present,) = opening(
                conn, [("SELECT sha256 FROM store_files WHERE sha256 = ANY(%s)", ([sha],))])
            if not present:
                conn.execute("ROLLBACK")
                if tried:
                    raise Busy(vid)
                retries += 1
                write_blob()
                continue
            ended = finish(conn, WRITE_VERSION, (vid, "org1", [sha], vid))
            return {"held_ms": (ended - granted) * 1000, "retries": retries}
    raise Busy(vid)


def purger(writers: ConnectionPool, stop: threading.Event, removed: list[int]) -> None:
    while not stop.wait(1.0):
        with writers.connection() as conn:
            opening(conn, [])
            n = conn.execute(
                "DELETE FROM store_files f WHERE NOT EXISTS (SELECT 1 FROM store_versions v "
                "WHERE f.sha256 = ANY(v.files))"
            ).rowcount
            conn.execute("COMMIT")
            removed.append(n)


def background(counters: ConnectionPool, readers: ConnectionPool, stop: threading.Event,
               lat: dict[str, list[float]]) -> list[threading.Thread]:
    def counter(k: str) -> None:
        while not stop.is_set():
            t0 = time.perf_counter()
            with counters.connection() as conn:
                conn.execute("UPDATE counters SET n = n + 1 WHERE k = %s", (k,))
            lat["counters"].append((time.perf_counter() - t0) * 1000)
            time.sleep(0.005)

    def reader(n: int) -> None:
        i = 0
        while not stop.is_set():
            i += 1
            t0 = time.perf_counter()
            with readers.connection() as conn:
                conn.execute("SELECT v FROM items WHERE id = %s", (f"i{(i * 7 + n) % 1000 + 1}",)
                             ).fetchone()
            lat["readers"].append((time.perf_counter() - t0) * 1000)
            time.sleep(0.005)

    threads = [threading.Thread(target=counter, args=(f"c{k}",)) for k in (1, 2)]
    threads += [threading.Thread(target=reader, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    return threads


def pools(url: str) -> dict[str, ConnectionPool]:
    made = {
        "writers": ConnectionPool(url, min_size=2, max_size=2, kwargs={"autocommit": True}),
        "unchained": ConnectionPool(url, min_size=0, max_size=2, kwargs={"autocommit": True}),
        "counters": ConnectionPool(url, min_size=2, max_size=2, kwargs={"autocommit": True}),
        "readers": ConnectionPool(url, min_size=4, max_size=4, kwargs={"autocommit": True}),
    }
    for p in made.values():
        p.wait(timeout=30)
    return made


def part_a(route: str, url: str) -> bool:
    ok_all = True
    for form in ("idle", "today", "before"):
        with psycopg.connect(url, autocommit=True) as c:
            c.execute("TRUNCATE store_files, store_versions, chain")
        p = pools(url)
        lat: dict[str, list[float]] = {"counters": [], "readers": []}
        stop = threading.Event()
        bg = background(p["counters"], p["readers"], stop, lat)
        removed: list[int] = []
        results: list[dict[str, Any]] = []
        busy = [0]
        t0 = time.perf_counter()
        if form == "idle":
            time.sleep(10)
        else:
            purge = threading.Thread(target=purger, args=(p["writers"], stop, removed))
            purge.start()
            shas: list[tuple[str, bytes]] = []
            lock = threading.Lock()
            next_n = [0]

            def uploader() -> None:
                while True:
                    with lock:
                        n = next_n[0]
                        next_n[0] += 1
                    if n >= UPLOADS:
                        return
                    if n % 5 == 4 and shas:
                        sha, data = shas[(n * 3) % len(shas)]  # an earlier upload's blob again
                    else:
                        sha, data = blob(n)
                        if len(data) <= 4 * MiB:
                            with lock:
                                shas.append((sha, data))
                                del shas[:-10]
                    vid = f"v{n}"
                    try:
                        if form == "today":
                            r = upload_today(p["writers"], vid, sha, data)
                        else:
                            r = upload_before(p["writers"], p["unchained"], vid, sha, data,
                                              1.2 if n % 10 == 7 else 0.0)
                        r["mib"] = len(data) // MiB
                        results.append(r)
                    except Busy:
                        busy[0] += 1

            ups = [threading.Thread(target=uploader) for _ in range(4)]
            [u.start() for u in ups]
            [u.join() for u in ups]
            stop.set()
            purge.join()
        stop.set()
        [t.join() for t in bg]
        took = time.perf_counter() - t0
        with psycopg.connect(url, autocommit=True) as c:
            missing = c.execute(
                "SELECT count(*) FROM store_versions v, unnest(v.files) f(sha) WHERE NOT EXISTS "
                "(SELECT 1 FROM store_files s WHERE s.sha256 = f.sha)").fetchone()[0]
            versions = c.execute("SELECT count(*) FROM store_versions").fetchone()[0]
            events = c.execute("SELECT count(*) FROM chain").fetchone()[0]
        for pool in p.values():
            pool.close()
        held_by_size: dict[int, list[float]] = {}
        for r in results:
            held_by_size.setdefault(r["mib"], []).append(r["held_ms"])
        ok = form == "idle" or (missing == 0 and versions + busy[0] == UPLOADS
                                and versions == events)
        ok_all &= ok
        say(T, f"{route}: A. {form}", ok, seconds=round(took, 1), versions=versions,
            busy=busy[0], missing_blobs=missing, retries=sum(r["retries"] for r in results),
            purged=sum(removed), purges=len(removed),
            held_ms_by_mib={k: summary(v) for k, v in sorted(held_by_size.items())},
            counters_ms=summary(lat["counters"]), readers_ms=summary(lat["readers"]))
    return ok_all


# ---- Part B ----

LIVE_NAMES = (
    "SELECT 1 FROM hub_versions v WHERE v.archive_sha256 = %s AND NOT EXISTS (SELECT 1 FROM "
    "hub_deletions d WHERE (d.namespace, d.name, d.version) = (v.namespace, v.name, v.version))"
)
REMOVE_UNLESS_LIVE = (
    "DELETE FROM hub_archives WHERE archive_sha256 = %s AND NOT EXISTS (" + LIVE_NAMES + ")"
)


def publish(url: str, ns: str, name: str, ver: str, data: bytes, *, refuse: bool = False,
            hooks: dict[str, Callable[[], None]] | None = None) -> str:
    """The plan's publish: reader checks, the archive before the lock unless a version names
    it, the session's keyed reads in its opening, refused (an existing version, or `refuse`,
    a check under the lock that fails) by its own delete, a missing archive written again once."""
    hooks = hooks or {}
    sha = hashlib.sha256(data).hexdigest()
    with psycopg.connect(url, autocommit=True) as c:
        named = c.execute("SELECT 1 FROM hub_versions WHERE archive_sha256 = %s", (sha,)).fetchone()
        exists = c.execute("SELECT 1 FROM hub_versions WHERE (namespace, name, version) = "
                           "(%s, %s, %s)", (ns, name, ver)).fetchone()
    hooks.get("after_reader_check", lambda: None)()
    if exists:
        return "refused at the reader"

    def write_archive() -> None:
        if not named:
            with psycopg.connect(url, autocommit=True) as c:
                c.execute("INSERT INTO hub_archives VALUES (%s, %s) ON CONFLICT DO NOTHING",
                          (sha, data))
    write_archive()
    hooks.get("after_archive", lambda: None)()
    for tried in range(2):
        with psycopg.connect(url, autocommit=True) as c:
            _, (present, version) = opening(c, [
                ("SELECT 1 FROM hub_archives WHERE archive_sha256 = %s", (sha,)),
                ("SELECT EXISTS (SELECT 1 FROM hub_deletions d WHERE (d.namespace, d.name, "
                 "d.version) = (%s, %s, %s)) FROM hub_versions WHERE (namespace, name, version) = "
                 "(%s, %s, %s)", (ns, name, ver, ns, name, ver)),
            ])
            hooks.get("in_opening", lambda: None)()
            if version or refuse:
                with c.pipeline():
                    c.execute(REMOVE_UNLESS_LIVE, (sha, sha))
                    c.execute("COMMIT")
                return "refused under the lock, its archive removed unless a live version needs it"
            if not present:
                c.execute("ROLLBACK")
                if tried:
                    return "busy"
                write_archive()
                continue
            with c.pipeline():
                c.execute("INSERT INTO hub_versions VALUES (%s, %s, %s, %s)", (ns, name, ver, sha))
                c.execute("INSERT INTO chain (subject, kind) VALUES (%s, 'version.published')",
                          (f"{ns}/{name}@{ver}",))
                c.execute("COMMIT")
            return "published" + (" after one retry" if tried else "")
    return "busy"


def takedown(url: str, ns: str, name: str, ver: str) -> None:
    with psycopg.connect(url, autocommit=True) as c:
        (sha,) = c.execute("SELECT archive_sha256 FROM hub_versions WHERE (namespace, name, "
                           "version) = (%s, %s, %s)", (ns, name, ver)).fetchone()
        opening(c, [])
        c.execute("INSERT INTO hub_deletions VALUES (%s, %s, %s)", (ns, name, ver))
        c.execute(REMOVE_UNLESS_LIVE, (sha, sha))
        c.execute("COMMIT")


def purge_archives(url: str, hooks: dict[str, Callable[[], None]] | None = None) -> int:
    hooks = hooks or {}
    with psycopg.connect(url, autocommit=True) as c:  # candidates on a reader: a hint
        found = [r[0] for r in c.execute(
            "SELECT archive_sha256 FROM hub_archives a WHERE NOT EXISTS (SELECT 1 FROM "
            "hub_versions v WHERE v.archive_sha256 = a.archive_sha256 AND NOT EXISTS (SELECT 1 "
            "FROM hub_deletions d WHERE (d.namespace, d.name, d.version) = "
            "(v.namespace, v.name, v.version)))").fetchall()]
    hooks.get("after_scan", lambda: None)()
    removed = 0
    with psycopg.connect(url, autocommit=True) as c:
        opening(c, [])
        for sha in found[:1000]:
            removed += c.execute(REMOVE_UNLESS_LIVE, (sha, sha)).rowcount
        c.execute("COMMIT")
    return removed


def no_version_without_archive(url: str) -> int:
    with psycopg.connect(url, autocommit=True) as c:
        return c.execute(
            "SELECT count(*) FROM hub_versions v WHERE NOT EXISTS (SELECT 1 FROM hub_deletions d "
            "WHERE (d.namespace, d.name, d.version) = (v.namespace, v.name, v.version)) AND NOT "
            "EXISTS (SELECT 1 FROM hub_archives a WHERE a.archive_sha256 = v.archive_sha256)"
        ).fetchone()[0]


def archive_present(url: str, data: bytes) -> bool:
    with psycopg.connect(url, autocommit=True) as c:
        return c.execute("SELECT 1 FROM hub_archives WHERE archive_sha256 = %s",
                         (hashlib.sha256(data).hexdigest(),)).fetchone() is not None


def in_turn(first: Callable[[], Any], second: Callable[[], Any], gate: str) -> tuple[Any, Any]:
    """Run `first` and `second` at once, `second` held at its hook `gate` until `first` ends."""
    done = threading.Event()
    out: dict[str, Any] = {}

    def a() -> None:
        out["first"] = first()
        done.set()

    t = threading.Thread(target=a)
    t.start()
    out["second"] = second({gate: done.wait})
    t.join()
    return out["first"], out["second"]


def part_b(route: str, url: str) -> bool:
    ok_all = True
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("TRUNCATE store_files, store_versions, hub_archives, hub_versions, "
                  "hub_deletions, chain")

    def check(case: str, ok: bool, **figures: Any) -> None:
        nonlocal ok_all
        missing = no_version_without_archive(url)
        ok = ok and missing == 0
        ok_all &= ok
        say(T, f"{route}: B. {case}", ok, versions_without_archive=missing, **figures)

    # over-quota: the quota read on a reader before any blob; refused uploads leave no bytes
    quota = 10 * MiB
    with psycopg.connect(url, autocommit=True) as c:
        data = os.urandom(9 * MiB)
        sha = hashlib.sha256(data).hexdigest()
        c.execute("INSERT INTO store_files VALUES (%s, %s, %s)", (sha, len(data), data))
        c.execute("INSERT INTO store_versions VALUES ('q0', 'orgq', %s)", ([sha],))
        before = c.execute("SELECT count(*), coalesce(sum(size), 0) FROM store_files").fetchone()
        refused = 0
        for _ in range(5):
            data = os.urandom(4 * MiB)
            used = c.execute(
                "SELECT coalesce(sum(f.size), 0) FROM store_versions v, unnest(v.files) s(sha) "
                "JOIN store_files f ON f.sha256 = s.sha WHERE v.org = 'orgq'").fetchone()[0]
            if used + len(data) > quota:
                refused += 1
                continue
            c.execute("INSERT INTO store_files VALUES (%s, %s, %s)",
                      (hashlib.sha256(data).hexdigest(), len(data), data))
        after = c.execute("SELECT count(*), coalesce(sum(size), 0) FROM store_files").fetchone()
    check("an over-quota organization's refused uploads leave no bytes",
          refused == 5 and before == after, refused=refused, files_before=list(before),
          files_after=list(after))

    a1, b1 = os.urandom(MiB), os.urandom(MiB)
    r1 = publish(url, "ns", "a", "1", a1)
    r2 = publish(url, "ns", "a", "1", b1)  # its version exists: refused at the reader
    # refused under the lock (a check there fails: a key revoked since the reader's check)
    r3 = publish(url, "ns", "a", "2", b1, refuse=True)
    check("a refused publish leaves no archive", r1.startswith("published")
          and not archive_present(url, b1) and archive_present(url, a1),
          first=r1, second_same_version=r2, refused_under_lock=r3)

    c1 = os.urandom(MiB)
    publish(url, "ns", "b", "1", c1)
    takedown(url, "ns", "b", "1")
    gone = not archive_present(url, c1)
    r = publish(url, "ns", "b", "1", c1)
    check("a deleted version republished leaves its archive deleted",
          gone and not archive_present(url, c1), takedown_removed=gone, republish=r)

    d1 = os.urandom(MiB)
    bad, good = in_turn(lambda: publish(url, "ns", "c", "1", d1, refuse=True),
                        lambda hooks: publish(url, "ns", "c", "1", d1, hooks=hooks),
                        "after_archive")
    check("a refused publish first, then a concurrent publish of the same archive",
          good.startswith("published") and archive_present(url, d1), refused=bad, other=good)
    d2 = os.urandom(MiB)
    good, bad = in_turn(lambda: publish(url, "ns", "c", "2", d2),
                        lambda hooks: publish(url, "ns", "c", "3", d2, refuse=True, hooks=hooks),
                        "after_archive")
    check("a publish first, then a refused publish of the same archive",
          good.startswith("published") and archive_present(url, d2), other=good, refused=bad)

    # P2 republishes ns/d@1 and its reader check runs before P1's publish of it commits (so it
    # slips past); P1 publishes, the version is taken down (its archive removed), and only then
    # does P2 write the archive (restoring the taken-down bytes) and open its session.
    e1 = os.urandom(MiB)
    read, go = threading.Event(), threading.Event()
    out: list[str] = []

    def hold() -> None:
        read.set()
        go.wait()

    t = threading.Thread(target=lambda: out.append(
        publish(url, "ns", "d", "1", e1, hooks={"after_reader_check": hold})))
    t.start()
    read.wait()
    first = publish(url, "ns", "d", "1", e1)
    takedown(url, "ns", "d", "1")
    gone = not archive_present(url, e1)
    go.set()
    t.join()
    check("a republish past the reader check after a takedown",
          gone and not archive_present(url, e1), first=first, takedown_removed=gone,
          republish=out[0], taken_down_bytes_left=archive_present(url, e1))

    f1 = os.urandom(MiB)
    with psycopg.connect(url, autocommit=True) as c:  # an orphan: a crash's archive
        c.execute("INSERT INTO hub_archives VALUES (%s, %s)", (hashlib.sha256(f1).hexdigest(), f1))
    removed, pub = in_turn(lambda: purge_archives(url),
                           lambda hooks: publish(url, "ns", "e", "1", f1, hooks=hooks),
                           "after_archive")
    check("purge-archives first, then a publish of the archive it removes",
          pub.startswith("published") and archive_present(url, f1), removed=removed,
          publish=pub)
    f2 = os.urandom(MiB)
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("INSERT INTO hub_archives VALUES (%s, %s)", (hashlib.sha256(f2).hexdigest(), f2))
    pub, removed = in_turn(lambda: publish(url, "ns", "e", "2", f2),
                           lambda hooks: purge_archives(url, hooks={"after_scan": hooks[
                               "after_scan"]}), "after_scan")
    check("a publish first, then purge-archives whose scan found the archive",
          pub.startswith("published") and archive_present(url, f2), publish=pub,
          removed=removed)
    return ok_all


def main() -> int:
    ok = True
    with database("t4") as name:
        u = urls(name)
        with psycopg.connect(u["straight"], autocommit=True) as c:
            for s in SCHEMA:
                c.execute(s)
        for route, url in u.items():
            ok &= part_b(route, url)
        for route, url in u.items():
            ok &= part_a(route, url)
    say(T, "all", ok)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
