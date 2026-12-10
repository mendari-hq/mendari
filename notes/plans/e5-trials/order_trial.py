# SPDX-License-Identifier: Apache-2.0
"""E5's order trial (`notes/plans/e5-log.md`, phase 0): a writer killed (`SIGKILL`) between its
insert and its commit, 1,000 times on each route (SQLite, Postgres straight, Postgres through
PgBouncer), beside eight writers that record decisions and the reader of `tests/test_log_order.py`.

Each time, a process of its own opens the store, takes the chain's lock, chains two events in a
statement of its own (their `seq`s answered) and says so; it never commits. The trial then holds:

- while it lives (`HELD_READS` reads): no read sees its events, nor any event from its `seq` on, as
  every other writer waits for the lock it holds;
- once it is killed, and until another writer's event is read: no read sees its events, and on
  Postgres the first read that sees a later event finds that the killed writer's backend no longer
  holds the chain's lock;
- over the whole run: no event becomes visible below one already read, each follows the one before
  (`OrderReader`), none of the killed writers' is ever read, the reader missed none, and the chain
  verifies.

Throwaway: kept so that its figures can be made again, never imported. From the repository's root:

    uv run python notes/plans/e5-trials/order_trial.py \\
      > notes/plans/e5-trials/results/order_trial.jsonl

One JSON line a route, with the machine's load (1, 5 and 15 minutes) as it began and ended; the exit
status is 1 if anything failed. `--kills`, `--routes sqlite,straight,pgbouncer`; `E5_DIRECT` and
`E5_POOLED` override the two Postgres routes (the containers of CLAUDE.md). The Postgres database,
`e5trials_order_<hex>`, is made for each route and dropped. Every text is synthetic.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import signal
import statistics
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))  # `tests.support.log_order`

from tests.support.log_order import OrderReader  # noqa: E402

from mendari.core.agent import load_agent  # noqa: E402
from mendari.core.audit import AuditStore  # noqa: E402
from mendari.core.decision import Decision  # noqa: E402
from mendari.core.spec import Outcome  # noqa: E402

DIRECT = os.environ.get(
    "E5_DIRECT", "postgresql://postgres:mendari-test@127.0.0.1:56432/mendari_test"
)
POOLED = os.environ.get(
    "E5_POOLED", "postgresql://postgres:mendari-test@127.0.0.1:56433/mendari_test"
)
WRITERS = 8
PAUSE_S = 0.02  # between two records of one writer: SQLite's lock is not handed over in turn
HELD_READS = 5
ANSWER_S = 120.0  # the longest wait for a writer to insert, or for the next event after a kill
MESSAGE = {"message": {"body": "Synthetic: a refill of the blood pressure tablets, please."}}
SETTINGS = {
    "MENDARI_DB_WRITERS": str(WRITERS // 2),
    "MENDARI_DB_POOL": "2",
    "MENDARI_DB_COUNTERS": "1",
    "MENDARI_DB_LOCK_WAIT_S": "60",
    "MENDARI_DB_STATEMENT_S": "60",
}


def load() -> str:
    return "/".join(f"{value:.1f}" for value in os.getloadavg())


def killed_writer(target: str, subject: str, said: Any) -> None:
    """The process that is killed: its events inserted under the chain's lock, never committed."""
    with AuditStore(target) as store, store._db.session(exclusive=True) as db:
        entries = [(subject, {"key_id": "synthetic"})] * 2
        chained = store._append_many(db, "input_hash.epoch", entries)
        backend = None
        if store._db.kind == "postgres":
            row = db.one("SELECT pg_backend_pid() AS pid")
            backend = None if row is None else row["pid"]
        said.send(([int(event["seq"]) for event in chained], backend))
        signal.pause()


@contextmanager
def a_target(route: str) -> Iterator[str]:
    """An empty database of the route's own, dropped at the end."""
    if route == "sqlite":
        with tempfile.TemporaryDirectory() as folder:
            yield str(Path(folder) / "order.db")
        return
    import psycopg

    name = f"e5trials_order_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(DIRECT, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    try:
        yield urlunsplit(
            urlsplit(DIRECT if route == "straight" else POOLED)._replace(path=f"/{name}")
        )
    finally:
        with psycopg.connect(DIRECT, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def still_holds(store: AuditStore, backend: int) -> bool:
    """Whether a Postgres backend holds an advisory lock (the chain's: it takes no other)."""
    with store._db.session(exclusive=False) as db:
        return bool(
            db.all(
                "SELECT 1 AS held FROM pg_locks WHERE pid = ? AND locktype = 'advisory' "
                "AND granted",
                (backend,),
            )
        )


def trial(route: str, kills: int) -> dict[str, Any]:
    base = replace(
        Decision(load_agent(ROOT / "tests" / "fixtures" / "agents" / "triage"))(MESSAGE),
        outcome=Outcome.HUMAN_REVIEW,
        outputs={"reply": "Synthetic reply.", "summary": "Synthetic summary."},
    )
    began, load_before = time.monotonic(), load()
    processes = multiprocessing.get_context("forkserver")
    faults: list[str] = []
    errors: list[str] = []
    subjects: set[str] = set()
    drawn: set[int] = set()
    passed_on: list[float] = []  # from the kill to the next event read, in milliseconds
    killed = held_reads = 0
    stop = threading.Event()

    def write(store: AuditStore) -> None:
        try:
            while not stop.wait(PAUSE_S):
                store.record(replace(base, id=uuid.uuid4().hex), MESSAGE)
        except BaseException as error:  # reported in the line, never lost in the thread
            errors.append(repr(error))

    with a_target(route) as target, AuditStore(target) as one, AuditStore(target) as other:
        reader = OrderReader(one)
        threads = [
            threading.Thread(target=write, args=(store,))
            for store in (one, other)
            for _ in range(WRITERS // 2)
        ]
        for thread in threads:
            thread.start()
        try:
            for n in range(kills):
                subject = f"killed-{n}"
                subjects.add(subject)
                heard, said = processes.Pipe(duplex=False)
                child = processes.Process(target=killed_writer, args=(target, subject, said))
                child.start()
                said.close()
                until = time.monotonic() + ANSWER_S
                while not heard.poll() and time.monotonic() < until:
                    reader.read()
                seqs, backend = heard.recv() if heard.poll() else ([], None)
                if not seqs:
                    faults.append(f"kill {n}: the writer never inserted")
                    child.kill()
                    child.join()
                    break
                drawn.update(seqs)
                for _ in range(HELD_READS):
                    reader.read()
                    held_reads += 1
                    if reader.last >= seqs[0]:
                        faults.append(
                            f"kill {n}: seq {reader.last} read while the writer of {seqs} held "
                            "the lock"
                        )
                if child.pid is None or not child.is_alive():
                    faults.append(f"kill {n}: the writer ended before it was killed")
                    break
                os.kill(child.pid, signal.SIGKILL)
                at = time.monotonic()
                while reader.last < seqs[0] and time.monotonic() < at + ANSWER_S:
                    reader.read()
                if reader.last < seqs[0]:
                    faults.append(f"kill {n}: no event after the writer of {seqs} was killed")
                    break
                passed_on.append(1000 * (time.monotonic() - at))
                if backend is not None and still_holds(one, backend):
                    faults.append(
                        f"kill {n}: seq {reader.last} read before the lock passed on from the "
                        f"writer of {seqs}"
                    )
                child.join()
                if child.exitcode != -signal.SIGKILL:
                    faults.append(f"kill {n}: the writer ended with {child.exitcode}")
                heard.close()
                killed += 1
                if errors:
                    break
        finally:
            stop.set()
            for thread in threads:
                thread.join()
        reader.read()
        faults += reader.faults
        seen = sorted(subjects & set(reader.seen.values()))
        # A `seq` drawn and rolled back is never drawn again on Postgres; on SQLite it is.
        again = sorted(drawn & set(reader.seen)) if route != "sqlite" else []
        missed = reader.missed()
        verified = one.verify()
    in_order = sorted(passed_on) or [0.0]
    return {
        "route": route,
        "ok": killed == kills
        and not (faults or errors or seen or again or missed)
        and bool(verified["ok"]),
        "kills": killed,
        "reads": reader.reads,
        "reads_while_held": held_reads,
        "events_read": len(reader.seen),
        "killed_events_read": seen,
        "killed_seqs_read": again,
        "events_missed": missed,
        "faults": faults[:20],
        "writer_errors": errors,
        "chain_verified": bool(verified["ok"]),
        "kill_to_next_event_ms": {
            "p50": round(statistics.median(in_order), 1),
            "p99": round(in_order[int(0.99 * (len(in_order) - 1))], 1),
            "max": round(in_order[-1], 1),
        },
        "took_s": round(time.monotonic() - began, 1),
        "load_before": load_before,
        "load_after": load(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="A writer killed between insert and commit.")
    parser.add_argument("--kills", type=int, default=1000)
    parser.add_argument("--routes", default="sqlite,straight,pgbouncer")
    args = parser.parse_args()
    os.environ.update(SETTINGS)
    # Each killed process is forked from one that has imported the store and opened nothing.
    multiprocessing.set_forkserver_preload(["mendari.core.audit", "psycopg", "psycopg_pool"])
    ok = True
    for route in args.routes.split(","):
        line = trial(route, args.kills)
        ok = ok and line["ok"]
        print(json.dumps(line), flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
