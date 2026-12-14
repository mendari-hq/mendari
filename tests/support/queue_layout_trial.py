# SPDX-License-Identifier: Apache-2.0
"""Compare a closed seed-41 SQLite queue to its private, prepared layout using the real reader."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mendari import AuditStore
from mendari.core import db, tenancy
from tests.support.bench_data import (
    JSON,
    ROOT,
    digest,
    elapsed,
    encoded,
    local_only,
    peak_bytes,
)
from tests.support.bench_data_engine import EMPTY, HOT, PRIMARY, SMALL
from tests.support.bench_data_http import _ExpectedQueue
from tests.support.bench_scale_limits import Guard, Limits
from tests.support.queue_layout import AGENT, INDEXES, OWNER, prepare

REFERENCE = ROOT / "notes/plans/e7-trials/engine-1m-41-sqlite-queue.json"


@dataclass(frozen=True)
class Page:
    org: str
    agent: str | None
    limit: int
    offset: int = 0


def observe(store: AuditStore, page: Page) -> JSON:
    """Collect one page's actual parameterized SQL. Plans and digests run outside the timer."""
    queries: list[JSON] = []
    original = db.SqliteSession.all

    def traced(
        session: db.SqliteSession, sql: str, params: Sequence[Any] = ()
    ) -> list[dict[str, Any]]:
        queries.append({"sql": sql, "params": list(params)})
        return original(session, sql, params)

    with patch.object(db.SqliteSession, "all", traced), tenancy.acting_for(page.org):
        start = time.perf_counter_ns()
        rows = store.query(
            review_status="pending", agent_id=page.agent, limit=page.limit, offset=page.offset
        )
        duration = elapsed(start)
    with store._db.snapshot() as session:
        for step in queries:
            plan = session.all("EXPLAIN QUERY PLAN " + step["sql"], step["params"])
            step["plan"] = [r["detail"] for r in plan]
    if not queries or any(r["org"] != page.org or r["review_status"] != "pending" for r in rows):
        raise ValueError("incorrect queue scope")
    if store._db.layout_revision:
        index = AGENT if page.agent else OWNER
        if (
            len(queries) != 1
            or not any(f"USING INDEX {index} (" in line for line in queries[0]["plan"])
            or any("TEMP B-TREE" in line for line in queries[0]["plan"])
        ):
            raise ValueError("unexpected expanded queue plan")
    return {
        "queries": queries,
        "returned": len(rows),
        "ids_sha256": digest(encoded([row["id"] for row in rows])),
        "rows_sha256": digest(encoded(rows)),
        "read_ms": duration,
    }


def compare(before: JSON, after: JSON, ids: str) -> None:
    if before["ids_sha256"] != ids or after["ids_sha256"] != ids:
        raise ValueError("queue order differs from independent witness")
    if before["rows_sha256"] != after["rows_sha256"] or before["returned"] != after["returned"]:
        raise ValueError("queue page content changed")


def validate(path: Path, reference: JSON) -> None:
    if (
        path.is_symlink()
        or not path.is_file()
        or path.stat().st_nlink != 1
        or any(
            path.with_name(path.name + suffix).exists() for suffix in ("-wal", "-shm", "-journal")
        )
    ):
        raise ValueError("a closed private fixture is required")
    if path.stat().st_size != reference["database_bytes"]:
        raise ValueError("unexpected seed file size")
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != reference["database_sha256"]:
            raise ValueError("unexpected seed digest")


def _trial(folder: Path, source: Path) -> JSON:
    reference = json.loads(REFERENCE.read_bytes())
    original = source / "seed.db"
    validate(original, reference)
    witness = _ExpectedQueue(
        source / "seed/queue.jsonl",
        {"queue_sha256": reference["queue_sha256"], "reviews": {"pending": reference["pending"]}},
    )
    pages = {
        f"{group}/{match}": Page(org, agent, 50)
        for group, org in (("hot", HOT), ("small", SMALL), ("empty", EMPTY))
        for match, agent in (("all", None), ("many", PRIMARY), ("missing", "e7-00/no-hits"))
    }
    pages.update(
        {
            "hot/default": Page(HOT, None, 100),
            "hot/cap": Page(HOT, None, 500),
            "hot/deep": Page(HOT, None, 50, witness.offset),
        }
    )
    copy = folder / "trial.db"
    if copy.exists() or copy.is_symlink():
        raise ValueError("private trial destination exists")
    if sys.platform == "darwin":
        subprocess.run(["cp", "-c", str(original), str(copy)], check=True)
    else:
        shutil.copyfile(original, copy)
    validate(copy, reference)
    if copy.samefile(original):
        raise ValueError("expected a private copy")
    arms: dict[str, JSON] = {}
    for revision, arm in enumerate(("original", "prepared")):
        if revision:
            prepare(str(copy))
        with AuditStore(copy, read_only=True) as store:
            if store._db.layout_revision != revision:
                raise ValueError("wrong opening layout")
            arms[arm] = {label: observe(store, page) for label, page in pages.items()}
    for label, page in pages.items():
        ids = (
            list(witness.last)
            if page.offset
            else [row["id"] for row in witness.first[page.org, page.agent][: page.limit]]
        )
        compare(arms["original"][label], arms["prepared"][label], digest(encoded(ids)))
    validate(original, reference)
    return {
        "qualifying": False,
        "scope": "single SQLite queue reads on one private recovered seed",
        "seed_source": reference["source"],
        "database_sha256": reference["database_sha256"],
        "queue_sha256": reference["queue_sha256"],
        "index_ddl": INDEXES,
        "matched_pages": len(pages),
        "arms": arms,
        "rss_bytes": peak_bytes(),
    }


def worker() -> None:
    sys.addaudithook(local_only)
    request = json.load(sys.stdin)
    try:
        result = _trial(Path(request["scratch"]), Path(request["source"]))
    except Exception as error:
        # Never send file paths, database values or exception text to the outer report.
        result = {"failed": type(error).__name__}
    print(json.dumps(result))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seed_directory", type=Path)
    args = parser.parse_args()
    source = args.seed_directory.resolve(strict=True)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT):
        raise SystemExit("a clean checkout is required")
    with tempfile.TemporaryDirectory(prefix="queue-layout-") as temp:
        guard = Guard(Path(temp), Limits(1536, 12288, 24576, 900))
        guard.preflight()
        guard.check(reserving=json.loads(REFERENCE.read_bytes())["database_bytes"])
        output = guard.run(
            [sys.executable, "-c", "from tests.support.queue_layout_trial import worker; worker()"],
            cwd=ROOT,
            env={
                "HOME": temp,
                "TMPDIR": temp,
                "PATH": os.environ["PATH"],
                "PYTHONPATH": str(ROOT / "src"),
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            request=encoded({"scratch": temp, "source": str(source)}),
        )
        result = json.loads(output)
        if "failed" in result:
            raise SystemExit(f"queue comparison failed ({result['failed']})")
        guard.check_rss(result["rss_bytes"])
        guard.check()
        print(
            json.dumps(
                {**result, "source": commit, "observed": guard.observations()},
                indent=2,
                sort_keys=True,
            )
        )


if __name__ == "__main__":
    main()
