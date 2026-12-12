# SPDX-License-Identifier: Apache-2.0
"""What the log costs and how fast it is (ADR-0039; notes/plans/e5-log.md, "What is measured and
reported"), each figure with the machine's one-minute load beside it:

    uv run python scripts/bench_log.py head    [--seconds 60] [--delays 0,1,5]
                                               [--batches 50,200,1000] [--sample DIR]
    uv run python scripts/bench_log.py store   [--leaves 1000000] [--backends sqlite,postgres]
                                               [--bytes-only]
    uv run python scripts/bench_log.py lag     [--seconds 60] [--backends postgres,sqlite]
    uv run python scripts/bench_log.py receipt --sample DIR
    ... [--json out.json]

- **head**: commit to signed head, p50 and p99. Real servers (`mendari serve`, as
  `scripts/bench_chain.py` starts them: sign-in, PHI mode `encrypt`, a live metered agent service)
  on Postgres, the database 0, 1 and 5 ms away (the same delay proxy), each with the log's key and
  `MENDARI_LOG_BATCH_MS` one of the batches, 8 callers deciding for `--seconds`. A poller on its
  own connection, straight to Postgres, reads the newest head's size every `POLL_S`; a decision's
  latency is from its answer reaching its caller (its commit is before) to the first poll that
  sees a head covering its `decision.created` leaf. So each figure is high by up to a poll and low
  by the answer's way back: a few milliseconds. Decisions a second under it are reported beside.
  With `--sample DIR`, the first setting leaves one decision's answer, its pending and full
  receipts and the log's trust entry in DIR for `receipt`.
- **store**: a log of `--leaves` leaves on each backend, filled with synthetic `notice` events of
  the organization `default` (a leaf's size does not depend on its event's payload) and integrated
  in full batches: the rate; the bytes of `log_leaves` with its indexes and of `log_tiles` a leaf
  (Postgres: as the batches left them, dead rows and all, and after `VACUUM FULL`); then
  `mendari log export` to a folder (its time and size, per million events), `mendari log verify
  --dir` and the TypeScript verifier's `verify-dir` on it (time and peak memory, `/usr/bin/time
  -l`; the TypeScript one only where `verifiers/log/dist` is built); then one turn of the
  integrator at 1, 100 and 4,096 new events on top (the time to read, build, sign and write, and
  on SQLite how long its write holds the database's write lock); then `log_tiles` at one event a
  batch (`ONE_A_BATCH` turns of one event each, from an empty log). With `--bytes-only`, the
  fill, its integration and the bytes, nothing after (ten million leaves in minutes, not hours).
- **lag**: the signer down: one server with the log's key signs a first head, then one without a
  key (no integrator runs: what a stopped signer leaves) takes 8 callers for `--seconds`; then the
  lag (the oldest event no head covers, its age) and a new integrator's catch-up, as a restarted
  engine's: from its walk's checkpoint to the head over every event, timed, and its turns.
- **receipt**: one receipt checked, pending receipt and answer with it (spec 10.2, steps 1 to 8,
  and 9.3), by Mendari's verifier in Python, by the TypeScript one in Node and in Chromium
  (Playwright's, where installed), each the median of many after a warm-up (a page's clock
  counts in steps of 0.1 ms, so Chromium's figure is that coarse).

Synthetic data only. Needs Postgres (Mendari's own test server, `MENDARI_TEST_DATABASE_URL`; never
another project's: `docker ps` first); each run makes its databases and drops them after."""

from __future__ import annotations

import argparse
import base64
import bisect
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import bench_chain as chain  # noqa: E402
import psycopg  # noqa: E402

FORMAT = "mendari-bench-log/1"
ORIGIN = chain.LOG_ORIGIN
KEY = bytes(range(32))  # the signer of the logs made in-process here: synthetic, like the data
DELAYS_MS = (0.0, 1.0, 5.0)
BATCHES_MS = (50, 200, 1_000)
CALLERS = 8
POLL_S = 0.002
COVER_WAIT_S = 30.0  # after the load, how long every decision may wait for a head over it
BATCH_SIZES = (1, 100, 4_096)
BATCH_REPEATS = {1: 30, 100: 30, 4_096: 10}
ONE_A_BATCH = 5_000
FILL_CHUNK = 10_000
TS_CLI = ROOT / "verifiers" / "log" / "dist" / "src" / "cli.js"
TS_INDEX = ROOT / "verifiers" / "log" / "dist" / "src" / "index.js"
RECEIPT_RUNS = 200


def load() -> float:
    return round(os.getloadavg()[0], 2)


def _percentile(ordered: Sequence[float], part: float) -> float:
    return ordered[min(len(ordered) - 1, int(part * len(ordered)))] if ordered else 0.0


def _spread_ms(values: Sequence[float]) -> dict[str, float]:
    ordered = sorted(values)
    return {
        "n": len(ordered),
        "p50": round(_percentile(ordered, 0.50) * 1000, 3),
        "p95": round(_percentile(ordered, 0.95) * 1000, 3),
        "p99": round(_percentile(ordered, 0.99) * 1000, 3),
        "max": round((ordered[-1] if ordered else 0.0) * 1000, 3),
    }


def _admin_url(args: argparse.Namespace) -> str:
    if not args.database_url:
        raise SystemExit("give --database-url (or MENDARI_TEST_DATABASE_URL)")
    return str(args.database_url)


def _policy(env: dict[str, str]) -> Any:
    from mendari.core.phi import PhiPolicy

    return PhiPolicy(
        mode="encrypt",
        key=base64.b64decode(env["MENDARI_PHI_KEY"]),
        hash_key=base64.b64decode(env["MENDARI_INPUT_HASH_KEY"]),
    )


# -- callers that keep what they decided -----------------------------------------------------


class Decider:
    """One caller on its own connection: each decision's id and when its answer arrived."""

    def __init__(self, port: int, key: str, body: bytes) -> None:
        self.connection = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
        self.headers = {"authorization": f"Bearer {key}", "content-type": "application/json"}
        self.body = body
        self.decided: list[tuple[str, float]] = []
        self.last: bytes = b""

    def decide(self) -> str:
        try:
            self.connection.request("POST", chain.DECIDE, body=self.body, headers=self.headers)
            answer = self.connection.getresponse()
        except (ConnectionError, http.client.RemoteDisconnected):
            self.connection.close()
            self.connection.request("POST", chain.DECIDE, body=self.body, headers=self.headers)
            answer = self.connection.getresponse()
        read = answer.read()
        arrived = time.time()
        if answer.status != 200:
            raise RuntimeError(f"a decision was refused ({answer.status}): {read[:300]!r}")
        decided = json.loads(read)
        if decided["outcome"] != "AUTO":
            raise RuntimeError(f"a decision was not automated: {decided.get('reasons')}")
        self.decided.append((str(decided["id"]), arrived))
        self.last = read
        return str(decided["id"])

    def get(self, path: str) -> tuple[int, bytes]:
        self.connection.request("GET", path, headers=self.headers)
        answer = self.connection.getresponse()
        return answer.status, answer.read()

    def close(self) -> None:
        self.connection.close()


def _decide_for(deciders: Sequence[Decider], seconds: float) -> float:
    """Every caller deciding for `seconds` at once: the time it took."""
    failed: list[BaseException] = []
    barrier = threading.Barrier(len(deciders) + 1)

    def run(caller: Decider) -> None:
        try:
            barrier.wait()
            deadline = time.perf_counter() + seconds
            while time.perf_counter() < deadline:
                caller.decide()
        except BaseException as error:
            failed.append(error)

    threads = [threading.Thread(target=run, args=(caller,)) for caller in deciders]
    for thread in threads:
        thread.start()
    barrier.wait()
    started = time.perf_counter()
    for thread in threads:
        thread.join()
    if failed:
        raise failed[0]
    return time.perf_counter() - started


class Poller:
    """The newest committed head's size, read every `POLL_S` on a connection of its own: when
    each size was first seen."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.seen: list[tuple[int, float]] = []  # (size, wall time), sizes rising
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        with psycopg.connect(self.url, autocommit=True) as connection:
            while not self._stop.is_set():
                row = connection.execute("SELECT COALESCE(MAX(size), 0) FROM log_heads").fetchone()
                size = int(row[0]) if row else 0
                if not self.seen or size > self.seen[-1][0]:
                    self.seen.append((size, time.time()))
                time.sleep(POLL_S)

    def size(self) -> int:
        return self.seen[-1][0] if self.seen else 0

    def covered_at(self, leaf: int) -> float | None:
        """When a head over `leaf` (a size past it) was first seen."""
        sizes = [size for size, _ in self.seen]
        at = bisect.bisect_right(sizes, leaf)
        return self.seen[at][1] if at < len(self.seen) else None

    def __enter__(self) -> Poller:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        self._thread.join()


def _created_leaves(url: str) -> dict[str, int]:
    """Each decision's `decision.created` leaf."""
    with psycopg.connect(url, autocommit=True) as connection:
        rows = connection.execute(
            "SELECT e.decision_id, l.leaf FROM audit_events e JOIN log_leaves l ON l.seq = e.seq "
            "WHERE e.event = 'decision.created'"
        ).fetchall()
    return {str(decision): int(leaf) for decision, leaf in rows}


# -- head: commit to signed head -------------------------------------------------------------


def _head_setting(
    admin_url: str,
    delay_ms: float,
    batch_ms: int,
    seconds: float,
    agent: dict[str, str],
    logs: Path,
    sample: Path | None,
) -> dict[str, Any]:
    from mendari.core.audit import AuditStore
    from mendari.core.log import export as log_export

    env = {**chain.server_settings(batch_ms), **agent}
    body = chain._routine_message()
    began = load()
    with ExitStack() as stack:
        name = stack.enter_context(chain._database(admin_url))
        straight = chain._with_database(admin_url, name)
        database = straight
        wire = None
        if delay_ms:
            parts = urlsplit(admin_url)
            address = (parts.hostname or "127.0.0.1", parts.port or 5432)
            wire = stack.enter_context(chain.proxy(address, delay_ms / 1000, process=True))
            database = chain._with_database(admin_url, name, host="127.0.0.1", port=wire.port)
        with AuditStore(straight, phi=_policy(env)) as store:
            key = store.create_api_key(
                name="bench", role="service", org="default", created_by="bench_log"
            )["key"]
        with chain._servers(1, database, env, logs) as servers:
            port = servers[0].port
            warm = Decider(port, key, body)
            for _ in range(chain.WARM):
                warm.decide()
            deciders = [Decider(port, key, body) for _ in range(CALLERS)]
            with Poller(straight) as poller:
                if wire is not None:
                    wire.reset()
                took = _decide_for(deciders, seconds)
                added = wire.counts().added if wire is not None else None
                decided = [each for caller in deciders for each in caller.decided]
                leaves = {}
                deadline = time.monotonic() + COVER_WAIT_S
                while time.monotonic() < deadline:
                    leaves = _created_leaves(straight)
                    wanted = max((leaves.get(d, 1 << 62) for d, _ in decided), default=0)
                    if poller.size() > wanted:
                        break
                    time.sleep(0.05)
            if sample is not None:
                _keep_sample(sample, deciders[0], straight, log_export)
            for caller in [warm, *deciders]:
                caller.close()
    latencies, uncovered = [], 0
    for decision, arrived in decided:
        at = poller.covered_at(leaves[decision]) if decision in leaves else None
        if at is None:
            uncovered += 1
        else:
            latencies.append(max(0.0, at - arrived))
    row = {
        "delay_ms": delay_ms,
        "batch_ms": batch_ms,
        "decisions": len(decided),
        "decisions_per_s": round(len(decided) / took, 2),
        "commit_to_head_ms": _spread_ms(latencies),
        "uncovered_after_wait": uncovered,
        "heads_seen": len(poller.seen),
        "load": [began, load()],
    }
    if added is not None:
        row["added_ms"] = round(added.mean * 1000, 3)
    return row


def _keep_sample(folder: Path, caller: Decider, url: str, log_export: Any) -> None:
    """One decision's answer, its pending receipt (in the answer) and its full receipt, and the
    log's root trust entry: what `receipt` checks."""
    from mendari.core.audit import AuditStore

    folder.mkdir(parents=True, exist_ok=True)
    answer = caller.last
    decision = json.loads(answer)
    status, full = caller.get(f"/api/log/receipts/{decision['id']}")
    if status != 200:
        raise RuntimeError(f"the receipt was not served ({status}): {full[:300]!r}")
    with AuditStore(url) as store:
        entry = log_export.root_entry(store)
    (folder / "answer.json").write_bytes(answer)
    (folder / "pending.json").write_text(json.dumps(decision["receipt"]))
    (folder / "receipt.json").write_bytes(full)
    (folder / "entry.json").write_text(json.dumps(entry))


def head(args: argparse.Namespace) -> dict[str, Any]:
    admin_url = _admin_url(args)
    os.environ["MENDARI_LOG_ORIGIN"] = ORIGIN  # each database's log is named as it is made
    rows = []
    with tempfile.TemporaryDirectory(prefix="mendari-bench-log-") as folder, ExitStack() as stack:
        logs = Path(folder)
        agent = stack.enter_context(chain._agent_service(logs))
        sample = args.sample
        for delay_ms in args.delays:
            for batch_ms in args.batches:
                row = _head_setting(
                    admin_url, delay_ms, batch_ms, args.seconds, agent, logs, sample
                )
                sample = None
                print(json.dumps(row), flush=True)
                rows.append(row)
    return {"head": rows}


# -- store: a log of a million leaves --------------------------------------------------------


def _fill(store: Any, count: int) -> None:
    """`count` synthetic events of the organization `default` on the chain."""
    made = 0
    while made < count:
        step = min(FILL_CHUNK, count - made)
        entries = [("notice", {"version": f"v{made + n}", "org": "default"}) for n in range(step)]
        with store._db.session(exclusive=True) as db:
            store._append_many(db, "notice.acknowledged", entries)
        made += step


def _integrated(integrator: Any) -> int:
    turns = 1
    while integrator.turn().more:
        turns += 1
    return turns


@contextmanager
def _target(backend: str, admin_url: str, folder: Path) -> Iterator[str]:
    if backend == "sqlite":
        folder.mkdir(parents=True, exist_ok=True)
        yield str(folder / "log.db")
        return
    with chain._database(admin_url) as name:
        yield chain._with_database(admin_url, name)


def _bytes_sqlite(path: str) -> dict[str, int]:
    import sqlite3

    with sqlite3.connect(path) as connection:
        rows = connection.execute("SELECT name, SUM(pgsize) FROM dbstat GROUP BY name").fetchall()
    sizes = {str(name): int(size) for name, size in rows}
    leaves = sum(
        size
        for name, size in sizes.items()
        if name.startswith(("log_leaves", "sqlite_autoindex_log_leaves"))
    )
    return {
        "log_leaves": leaves,
        "log_tiles": sum(size for name, size in sizes.items() if "log_tiles" in name),
        "audit_events": sum(size for name, size in sizes.items() if "audit_events" in name),
    }


def _bytes_postgres(url: str, *, vacuum: bool = False) -> dict[str, int]:
    with psycopg.connect(url, autocommit=True) as connection:
        if vacuum:
            connection.execute("VACUUM FULL log_tiles")
            connection.execute("VACUUM FULL log_leaves")
        row = connection.execute(
            "SELECT pg_total_relation_size('log_leaves'), pg_relation_size('log_leaves'), "
            "pg_total_relation_size('log_tiles'), pg_total_relation_size('audit_events'), "
            "(SELECT n_dead_tup FROM pg_stat_user_tables WHERE relname = 'log_tiles')"
        ).fetchone()
    assert row is not None
    return {
        "log_leaves": int(row[0]),
        "log_leaves_heap": int(row[1]),
        "log_tiles": int(row[2]),
        "audit_events": int(row[3]),
        "log_tiles_dead_rows": int(row[4] or 0),
    }


def _sized(backend: str, target: str, *, vacuum: bool = False) -> dict[str, int]:
    return _bytes_sqlite(target) if backend == "sqlite" else _bytes_postgres(target, vacuum=vacuum)


def _per_leaf(sizes: dict[str, int], leaves: int) -> dict[str, float]:
    return {
        name: round(value / leaves, 2)
        for name, value in sizes.items()
        if name in ("log_leaves", "log_leaves_heap", "log_tiles")
    }


def _timed_run(command: Sequence[str]) -> dict[str, Any]:
    """A command under `/usr/bin/time -l`: its time, its peak memory and its last line."""
    began = load()
    started = time.perf_counter()
    done = subprocess.run(
        ["/usr/bin/time", "-l", *command], capture_output=True, text=True, check=False
    )
    took = time.perf_counter() - started
    peak = re.search(r"(\d+)\s+maximum resident set size", done.stderr)
    said = (done.stdout.strip().splitlines() or [""])[-1]
    return {
        "exit": done.returncode,
        "said": re.sub(r"/\S+", "<path>", said),
        "seconds": round(took, 2),
        "peak_mb": round(int(peak.group(1)) / 1e6, 1) if peak else None,
        "load": [began, load()],
    }


def _batches(store: Any, integrator: Any, backend: str) -> dict[str, Any]:
    """One turn at 1, 100 and 4,096 new events, many times; on SQLite each write's hold."""
    holds: list[float] = []
    if backend == "sqlite":
        backend_db = store._db
        original = backend_db.unchained

        @contextmanager
        def timed(*given: Any, **named: Any) -> Iterator[Any]:
            started = time.perf_counter()
            with original(*given, **named) as db:
                yield db
            holds.append(time.perf_counter() - started)

        backend_db.unchained = timed
    found: dict[str, Any] = {}
    try:
        for size in BATCH_SIZES:
            took = []
            holds.clear()
            began = load()
            for _ in range(BATCH_REPEATS[size]):
                _fill(store, size)
                started = time.perf_counter()
                turn = integrator.turn()
                took.append(time.perf_counter() - started)
                if turn.leaves != size or not turn.signed:
                    raise RuntimeError(f"a turn of {size} events did {turn}")
            found[str(size)] = {"turn_ms": _spread_ms(took), "load": [began, load()]}
            if backend == "sqlite":
                found[str(size)]["write_lock_ms"] = _spread_ms(holds)
    finally:
        if backend == "sqlite":
            del backend_db.unchained
    return found


def _store_backend(backend: str, args: argparse.Namespace, folder: Path) -> dict[str, Any]:
    from mendari.core.audit import AuditStore
    from mendari.core.log import export as log_export
    from mendari.core.log.integrator import Integrator

    leaves_wanted = args.leaves
    found: dict[str, Any] = {"backend": backend}
    with _target(backend, args.database_url, folder) as target, AuditStore(target) as store:
        began, started = load(), time.perf_counter()
        _fill(store, leaves_wanted - 1)  # the bridge is leaf 0
        found["fill"] = {
            "seconds": round(time.perf_counter() - started, 1),
            "load": [began, load()],
        }
        integrator = Integrator(store, KEY, origin=ORIGIN)
        began, started = load(), time.perf_counter()
        turns = _integrated(integrator)
        took = time.perf_counter() - started
        found["integrate"] = {
            "leaves": leaves_wanted,
            "turns": turns,
            "seconds": round(took, 1),
            "us_a_leaf": round(took / leaves_wanted * 1e6, 1),
            "load": [began, load()],
        }
        sizes = _sized(backend, target)
        found["bytes"] = {"as_left": sizes, "a_leaf": _per_leaf(sizes, leaves_wanted)}
        if backend == "postgres":
            compact = _sized(backend, target, vacuum=True)
            found["bytes"]["vacuumed"] = compact
            found["bytes"]["a_leaf_vacuumed"] = _per_leaf(compact, leaves_wanted)
        if args.bytes_only:
            return found
        exported = folder / f"export-{backend}"
        began, started = load(), time.perf_counter()
        made = log_export.export(store, exported, origin=ORIGIN)
        took = time.perf_counter() - started
        if made is None or made.size != leaves_wanted:
            raise RuntimeError(f"the export made {made}")
        total = sum(path.stat().st_size for path in exported.rglob("*") if path.is_file())
        found["export"] = {
            "seconds": round(took, 1),
            "bytes": total,
            "mb_a_million_events": round(total / leaves_wanted, 1),
            "files": sum(1 for path in exported.rglob("*") if path.is_file()),
            "load": [began, load()],
        }
        entry = folder / f"entry-{backend}.json"
        entry.write_text(json.dumps(log_export.root_entry(store)))
        mendari = str(Path(sys.executable).parent / "mendari")
        found["verify_python"] = _timed_run(
            [mendari, "log", "verify", "--dir", str(exported), "--entry", str(entry)]
        )
        node = shutil.which("node")
        if node and TS_CLI.exists():
            found["verify_typescript"] = _timed_run(
                [node, str(TS_CLI), "verify-dir", str(exported), "--entry", str(entry)]
            )
        shutil.rmtree(exported, ignore_errors=True)
        found["batches"] = _batches(store, integrator, backend)
    with _target(backend, args.database_url, folder / "one") as target, AuditStore(target) as store:
        integrator = Integrator(store, KEY, origin=ORIGIN)
        _integrated(integrator)
        began, started = load(), time.perf_counter()
        for _ in range(ONE_A_BATCH):
            _fill(store, 1)
            integrator.turn()
        took = time.perf_counter() - started
        sizes = _sized(backend, target)
        found["one_a_batch"] = {
            "turns": ONE_A_BATCH,
            "seconds": round(took, 1),
            "bytes": sizes,
            "a_leaf": _per_leaf(sizes, ONE_A_BATCH + 1),
            "load": [began, load()],
        }
        if backend == "postgres":
            compact = _sized(backend, target, vacuum=True)
            found["one_a_batch"]["a_leaf_vacuumed"] = _per_leaf(compact, ONE_A_BATCH + 1)
    return found


def store_bench(args: argparse.Namespace) -> dict[str, Any]:
    os.environ["MENDARI_LOG_ORIGIN"] = ORIGIN
    rows = []
    for backend in args.backends:
        if backend == "postgres":
            _admin_url(args)
        with tempfile.TemporaryDirectory(prefix="mendari-bench-log-", dir=args.scratch) as folder:
            row = _store_backend(backend, args, Path(folder))
        print(json.dumps(row), flush=True)
        rows.append(row)
    return {"store": rows}


# -- lag: the signer down ---------------------------------------------------------------------


def _lag_backend(
    backend: str, args: argparse.Namespace, agent: dict[str, str], logs: Path, folder: Path
) -> dict[str, Any]:
    from mendari.core.audit import AuditStore
    from mendari.core.log.integrator import Integrator

    body = chain._routine_message()
    signed = chain.server_settings(args.batch)
    keyless = {k: v for k, v in signed.items() if not k.startswith("MENDARI_LOG_")}
    found: dict[str, Any] = {"backend": backend, "seconds_down": args.seconds}
    with _target(backend, args.database_url, folder) as target:
        with AuditStore(target, phi=_policy(signed)) as store:
            key = store.create_api_key(
                name="bench", role="service", org="default", created_by="bench_log"
            )["key"]
        with chain._servers(1, target, {**signed, **agent}, logs) as servers:
            first = Decider(servers[0].port, key, body)
            for _ in range(chain.WARM):
                first.decide()
            first.close()
            deadline = time.monotonic() + COVER_WAIT_S
            with AuditStore(target) as store:
                while time.monotonic() < deadline and not _covered(store):
                    time.sleep(0.1)
                if not _covered(store):
                    raise RuntimeError("the first server signed no head over its decisions")
        began = load()
        with chain._servers(1, target, {**keyless, **agent}, logs) as servers:
            deciders = [Decider(servers[0].port, key, body) for _ in range(CALLERS)]
            took = _decide_for(deciders, args.seconds)
            for caller in deciders:
                caller.close()
        decided = sum(len(caller.decided) for caller in deciders)
        with AuditStore(target) as store:
            behind, oldest = _behind(store)
            found["down"] = {
                "decisions": decided,
                "decisions_per_s": round(decided / took, 2),
                "events_uncovered": behind,
                "lag_s": round(oldest, 1),
                "load": [began, load()],
            }
            began, started = load(), time.perf_counter()
            integrator = Integrator(
                store, base64.b64decode(signed["MENDARI_LOG_KEY"]), origin=ORIGIN
            )
            turns = _integrated(integrator)
            took = time.perf_counter() - started
            if not _covered(store):
                raise RuntimeError("the catch-up left events no head covers")
            found["catch_up"] = {
                "seconds": round(took, 2),
                "turns": turns,
                "events": behind,
                "load": [began, load()],
            }
    return found


def _covered(store: Any) -> bool:
    with store._db.snapshot() as db:
        row = db.one(
            "SELECT (SELECT COALESCE(MAX(seq), 0) FROM audit_events) AS chained, "
            "(SELECT MAX(l.seq) FROM log_leaves l JOIN log_heads h ON h.size > l.leaf) AS covered"
        )
    return row is not None and row["covered"] is not None and row["chained"] == row["covered"]


def _behind(store: Any) -> tuple[int, float]:
    """How many events no signed head covers, and the age in seconds of the oldest of them."""
    from datetime import UTC, datetime

    with store._db.snapshot() as db:
        size = db.one("SELECT COALESCE(MAX(size), 0) AS size FROM log_heads")["size"]
        covered = db.one(
            "SELECT COALESCE(MAX(seq), 0) AS seq FROM log_leaves WHERE leaf < ?", (size,)
        )["seq"]
        rows = db.all(
            "SELECT COUNT(*) AS n, MIN(created_at) AS oldest FROM audit_events WHERE seq > ?",
            (covered,),
        )
    count, oldest = int(rows[0]["n"]), rows[0]["oldest"]
    if not oldest:
        return 0, 0.0
    when = datetime.fromisoformat(str(oldest).replace("Z", "+00:00"))
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return count, (datetime.now(UTC) - when).total_seconds()


def lag(args: argparse.Namespace) -> dict[str, Any]:
    os.environ["MENDARI_LOG_ORIGIN"] = ORIGIN
    rows = []
    with tempfile.TemporaryDirectory(prefix="mendari-bench-log-") as folder, ExitStack() as stack:
        logs = Path(folder)
        agent = stack.enter_context(chain._agent_service(logs))
        for backend in args.backends:
            if backend == "postgres":
                _admin_url(args)
            row = _lag_backend(backend, args, agent, logs, logs / backend)
            print(json.dumps(row), flush=True)
            rows.append(row)
    return {"lag": rows}


# -- receipt: one checked, in Python, Node and Chromium ----------------------------------------


def _python_receipt(sample: Path) -> dict[str, Any]:
    from mendari import log_format

    receipt = (sample / "receipt.json").read_bytes()
    pending = (sample / "pending.json").read_bytes()
    body = (sample / "answer.json").read_bytes()
    said = json.loads((sample / "entry.json").read_text())
    entry = log_format.trust_entry(said["origin"], said["kind"], said["from"], said["keys"])
    answer = log_format.Answer(log_format.ROUTES[0], body)

    def once() -> None:
        log_format.verify_receipt(receipt, entry, pending=pending, answer=answer)

    return _timed_calls(once)


def _timed_calls(call: Callable[[], None]) -> dict[str, Any]:
    for _ in range(20):
        call()
    took = []
    began = load()
    for _ in range(RECEIPT_RUNS):
        started = time.perf_counter()
        call()
        took.append(time.perf_counter() - started)
    return {**_spread_ms(took), "load": [began, load()]}


_NODE_SCRIPT = """
import { readFileSync } from "node:fs";
const [index, folder, runs] = process.argv.slice(1);
const v = await import(index);
const read = (name) => new Uint8Array(readFileSync(`${folder}/${name}`));
const entry = await v.parseTrustEntry(read("entry.json"));
const receipt = read("receipt.json");
const given = { pending: read("pending.json"),
  answer: { route: v.ROUTES[0], body: read("answer.json") } };
const once = () => v.verifyReceipt(receipt, { entry, introductions: [] }, given);
for (let i = 0; i < 20; i++) await once();
const took = [];
for (let i = 0; i < Number(runs); i++) {
  const t = process.hrtime.bigint(); await once();
  took.push(Number(process.hrtime.bigint() - t) / 1e6);
}
console.log(JSON.stringify(took));
"""

_PAGE_SCRIPT = """async ([files, runs]) => {
  const v = await import("/dist/src/index.js");
  const bytes = (text) => new TextEncoder().encode(text);
  const entry = await v.parseTrustEntry(bytes(files.entry));
  const receipt = bytes(files.receipt);
  const given = { pending: bytes(files.pending),
    answer: { route: v.ROUTES[0], body: bytes(files.answer) } };
  const once = () => v.verifyReceipt(receipt, { entry, introductions: [] }, given);
  for (let i = 0; i < 20; i++) await once();
  const took = [];
  for (let i = 0; i < runs; i++) {
    const t = performance.now(); await once(); took.push(performance.now() - t);
  }
  return took;
}"""


def _from_ms(took: Sequence[float]) -> dict[str, float]:
    return _spread_ms([value / 1000 for value in took])


def _node_receipt(sample: Path) -> dict[str, Any] | None:
    node = shutil.which("node")
    if node is None or not TS_INDEX.exists():
        return None
    began = load()
    done = subprocess.run(
        [
            node,
            "--input-type=module",
            "-e",
            _NODE_SCRIPT,
            "--",
            TS_INDEX.as_uri(),
            str(sample),
            str(RECEIPT_RUNS),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return {**_from_ms(json.loads(done.stdout)), "load": [began, load()]}


def _chromium_receipt(sample: Path) -> dict[str, Any] | None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None
    if not TS_INDEX.exists():
        return None
    dist = TS_INDEX.parent.parent
    files = {
        name: (sample / f"{name}.json").read_text()
        for name in ("entry", "receipt", "pending", "answer")
    }

    def serve(route: Any) -> None:
        path = urlsplit(route.request.url).path
        if path == "/":
            route.fulfill(body="<!doctype html><title>bench</title>", content_type="text/html")
            return
        if path.startswith("/dist/"):
            local = (dist / path[len("/dist/") :]).resolve()
            if local.is_file() and dist.resolve() in local.parents:
                route.fulfill(body=local.read_bytes(), content_type="text/javascript")
                return
        route.fulfill(status=404)

    began = load()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            page.route("**/*", serve)
            page.goto("http://localhost/")
            took = page.evaluate(_PAGE_SCRIPT, [files, RECEIPT_RUNS])
            version = browser.version
        finally:
            browser.close()
    return {**_from_ms(took), "chromium": version, "load": [began, load()]}


def receipt(args: argparse.Namespace) -> dict[str, Any]:
    sample = args.sample
    if sample is None or not (sample / "receipt.json").exists():
        raise SystemExit("give --sample DIR, a folder `head --sample DIR` filled")
    full = json.loads((sample / "receipt.json").read_text())
    return {
        "receipt": {
            "log_size": int(full["head"].split("\n")[1]),
            "proof_hashes": len(full["proof"]),
            "bytes": (sample / "receipt.json").stat().st_size,
            "python": _python_receipt(sample),
            "node": _node_receipt(sample),
            "chromium": _chromium_receipt(sample),
        }
    }


# -- the command ------------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("what", choices=("head", "store", "lag", "receipt"))
    parser.add_argument(
        "--database-url",
        default=os.environ.get("MENDARI_TEST_DATABASE_URL", ""),
        help="Postgres itself (Mendari's own test server); default MENDARI_TEST_DATABASE_URL",
    )
    parser.add_argument("--seconds", type=float, default=60.0)
    parser.add_argument("--delays", default=",".join(f"{d:g}" for d in DELAYS_MS))
    parser.add_argument("--batches", default=",".join(str(b) for b in BATCHES_MS))
    parser.add_argument("--batch", type=int, default=200, help="lag: the signer's batch, in ms")
    parser.add_argument("--leaves", type=int, default=1_000_000)
    parser.add_argument("--backends", default="sqlite,postgres")
    parser.add_argument("--scratch", default=tempfile.gettempdir(), help="store: where files go")
    parser.add_argument(
        "--bytes-only",
        action="store_true",
        help="store: the fill, its integration and the bytes only (for 10^7 leaves)",
    )
    parser.add_argument("--sample", type=Path, help="head: keep a receipt here; receipt: check it")
    parser.add_argument("--json", type=Path, help="write the measurement here")
    args = parser.parse_args(argv)
    args.delays = [float(d) for d in args.delays.split(",")]
    args.batches = [int(b) for b in args.batches.split(",")]
    args.backends = [b for b in args.backends.split(",") if b]
    measured = {"head": head, "store": store_bench, "lag": lag, "receipt": receipt}[args.what](args)
    result = {
        "format": FORMAT,
        "taken": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "machine": chain._machine(),
        **measured,
    }
    print(json.dumps(result, indent=2))
    if args.json:
        args.json.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    with suppress(KeyboardInterrupt):
        raise SystemExit(main())
