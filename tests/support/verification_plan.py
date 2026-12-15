# SPDX-License-Identifier: Apache-2.0
"""Inspect the query plans on a synthetic development cut, without exporting rows or SQL."""

from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
import tracemalloc
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mendari import AuditStore
from mendari.core.audit import _verify
from mendari.core.db import PostgresSession, Session, SqliteSession
from mendari.core.log.heads import REGISTRY_HEAD
from mendari.hub.registry import RegistryStore
from tests.support import bench_data
from tests.support.bench_data_fixture import Scenario

JSON = dict[str, Any]


def _what(sql: str) -> str:
    if " AS first_seq FROM audit_events " in sql:
        return "ancestors"
    if " AS outcome_seq FROM audit_events " in sql:
        return "settlement"
    if " FROM notes WHERE id IN" in sql:
        return "notes"
    if " FROM decisions WHERE id IN" in sql:
        return "parents" if "record" not in sql else "decisions"
    if " AS position FROM decisions " in sql:
        return "state"
    if " FROM audit_events WHERE " in sql and "ORDER BY seq LIMIT" in sql:
        return "note_events" if "note.erased" in sql else "chain"
    return "other"


_PAGED = re.compile(
    r"SELECT [a-z0-9_, ]+ FROM (hub_\w+)(?: WHERE \([a-z0-9_, ]+\) > \([?, ]+\))? ORDER BY"
)


def registry_stage(sql: str) -> str:
    """The table a statement of the registry's `verify` pages through, `log` for what its signed
    tree's walk reads, or `other`."""
    if sql.startswith(REGISTRY_HEAD) and " ORDER BY size, time LIMIT " in sql:
        return "hub_log_heads"
    paged = _PAGED.match(sql)
    if paged is not None:
        return paged[1]
    return "log" if "hub_log_leaves l " in sql or "FROM hub_log_tiles" in sql else "other"


def _pg(tree: JSON) -> JSON:
    work = [tree]
    indexed = scan = spill = False
    examined = 0
    while work:
        node = work.pop()
        work.extend(node.get("Plans", ()))
        indexed |= node.get("Index Name") == "audit_events_decision"
        if node.get("Relation Name") == "audit_events":
            scan |= node["Node Type"] == "Seq Scan"
            examined += node["Actual Loops"] * (
                node["Actual Rows"] + node.get("Rows Removed by Filter", 0)
            )
        spill |= bool(node.get("Temp Written Blocks", 0))
    return {
        "index": indexed,
        "scan_history": scan,
        "spill": spill,
        "rows_touched": examined,
        "shared_hits": tree["Shared Hit Blocks"],
        "shared_reads": tree["Shared Read Blocks"],
    }


def plans(db: Session, names: list[str], before: int) -> JSON:
    """Replay the exact parameterized reader queries under EXPLAIN in an isolated snapshot."""
    if not 0 < len(names) <= _verify._VERIFY_BATCH or len(set(names)) != len(names):
        raise ValueError("expected one nonempty batch of distinct subjects")
    statements: dict[str, tuple[str, Sequence[Any]]] = {}

    def record(sql: str, params: Sequence[Any] = ()) -> list[JSON]:
        label = _what(sql)
        if label in statements:
            raise RuntimeError("more than one query for a single batch")
        statements[label] = sql, params
        return []

    with patch.object(db, "all", record):
        _verify._earlier(db, set(names), before)
        _verify._settlement(db, names)
    result: JSON = {}
    if set(statements) != {"ancestors", "settlement"}:
        raise RuntimeError("missing plan")
    for key, (sql, params) in statements.items():
        if db.kind == "sqlite":
            found = db.all("EXPLAIN QUERY PLAN " + sql, params)
            detail = [row["detail"] for row in found]
            metrics: JSON = {
                "index": any("audit_events_decision" in text for text in detail),
                "scan_history": any(
                    text.startswith(("SCAN audit_events", "SCAN last_outcome")) for text in detail
                ),
                "spill": any("TEMP B-TREE" in text for text in detail),
            }
        else:
            plan = db.all("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON, TIMING OFF) " + sql, params)
            metrics = _pg(plan[0]["QUERY PLAN"][0]["Plan"])
        result[key] = {"subjects": len(names), **metrics}
    return result


def measure_registry(store: RegistryStore) -> JSON:
    """Each stage's statements and rows in one `verify`, and the most Python held meanwhile."""
    kind = SqliteSession if store.backend == "sqlite" else PostgresSession
    original = kind.all
    queries: Counter[str] = Counter()
    returned: Counter[str] = Counter()
    largest: Counter[str] = Counter()

    def counted(self: Any, sql: str, params: Sequence[Any] = ()) -> list[JSON]:
        rows: list[JSON] = original(self, sql, params)
        stage = registry_stage(sql)
        queries[stage] += 1
        returned[stage] += len(rows)
        largest[stage] = max(largest[stage], len(rows))
        return rows

    tracemalloc.start()
    try:
        with patch.object(kind, "all", counted):
            checked = store.verify(nul_bytes=True)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    if not checked["ok"]:
        raise RuntimeError("fixture did not verify")
    return {
        "checked": checked["events"],
        "queries": dict(queries),
        "returned": dict(returned),
        "largest": dict(largest),
        "python_peak_bytes": peak,
    }


def measure(store: AuditStore) -> JSON:
    with store._db.snapshot(long=True) as db:
        kind = type(db)
        sample = db.all("SELECT id FROM decisions ORDER BY id LIMIT ?", (_verify._VERIFY_BATCH,))
        newest = db.one("SELECT MAX(seq) AS last_seq FROM audit_events")
        if not sample or not newest:
            raise RuntimeError("empty verification fixture")
        plan = plans(db, [r["id"] for r in sample], int(newest["last_seq"]) + 1)
    original = kind.all
    queries: Counter[str] = Counter()
    returned: Counter[str] = Counter()

    def counted(self: Session, sql: str, params: Sequence[Any] = ()) -> list[JSON]:
        rows: list[JSON] = original(self, sql, params)
        label = _what(sql)
        queries[label] += 1
        returned[label] += len(rows)
        return rows

    result = {"plans": plan}
    full_count = 0
    full_head = None
    for tail in (False, True):
        queries.clear()
        returned.clear()
        with patch.object(kind, "all", counted):
            checked = store.verify(notes=not tail, since_checkpoint=tail)
        if not checked["ok"]:
            raise RuntimeError("fixture did not verify")
        if not tail:
            full_count, full_head = checked["events"], checked["head"]
        elif (
            not checked.get("checkpoint")
            or not 0 < checked["events"] < full_count
            or checked["head"] != full_head
        ):
            raise RuntimeError("expected a nonempty checkpoint suffix of the same verified cut")
        result["tail" if tail else "full"] = {
            "checked": checked["events"],
            "notes": checked.get("notes"),
            "queries": dict(queries),
            "returned": dict(returned),
        }
    return result


def main() -> int:
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--backend", choices=bench_data.BACKENDS, required=True)
    args.add_argument("--profile", choices=bench_data.PROFILES, default="engine")
    options = args.parse_args()
    if any(key.startswith(bench_data.SETTINGS) for key in os.environ):
        args.error("use a clean shell")
    recipe = bench_data.Recipe(options.profile, 10000, 41)
    try:
        with tempfile.TemporaryDirectory() as scratch:
            folder = Path(scratch)
            with bench_data._databases(folder, options.backend) as targets:
                target = targets("seed")
                seeded = bench_data._child(recipe, "seed", target, folder / "seed", {})
                with Scenario(recipe).open(target, read_only=True) as store:
                    result = (
                        measure(store) if isinstance(store, AuditStore) else measure_registry(store)
                    )
                    result["backend"] = options.backend
                    result["fixture_sha256"] = seeded["fixture"]["sha256"]
        print(json.dumps(result, sort_keys=True))
    except Exception as exc:
        print(json.dumps({"failed": type(exc).__name__}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
