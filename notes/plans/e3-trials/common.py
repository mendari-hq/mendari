# SPDX-License-Identifier: Apache-2.0
"""What the E3 trials (`notes/plans/e3-completion.md`, section 4; their record ADR-0038) share:
the two routes to Mendari's test Postgres, a database of a trial's own made and dropped, the
machine's load, the delay proxy, and a line of results.

Throwaway: kept beside the plan so that each figure in ADR-0038 can be made again, never
imported by `src/` or `tests/`. Run each trial from the repository's root:

    uv run python notes/plans/e3-trials/t1_opening.py

`E3_DIRECT` and `E3_POOLED` override the two routes; the defaults are the containers of
CLAUDE.md (`mendari-pg-test`, and PgBouncer `mendari-pgbouncer-test` in transaction mode).
Every database a trial makes is named `e3trials_<trial>_<hex>` and dropped at its end.
"""

from __future__ import annotations

import json
import os
import statistics
import sys
import time
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import psycopg

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))  # `tests.support.delay_proxy`

DIRECT = os.environ.get(
    "E3_DIRECT", "postgresql://postgres:mendari-test@127.0.0.1:56432/mendari_test"
)
POOLED = os.environ.get(
    "E3_POOLED", "postgresql://postgres:mendari-test@127.0.0.1:56433/mendari_test"
)
ROUTES = {"straight": DIRECT, "pgbouncer": POOLED}


def load() -> str:
    one, five, fifteen = os.getloadavg()
    return f"{one:.1f}/{five:.1f}/{fifteen:.1f}"


def with_database(url: str, name: str) -> str:
    parts = urlsplit(url)
    query = "sslmode=disable"  # the delay proxy reads the protocol: no TLS
    return urlunsplit(parts._replace(path=f"/{name}", query=query))


def host_port(url: str) -> tuple[str, int]:
    parts = urlsplit(url)
    return parts.hostname or "127.0.0.1", parts.port or 5432


def through(url: str, port: int) -> str:
    """`url` with its host and port the delay proxy's."""
    parts = urlsplit(url)
    netloc = f"{parts.username}:{parts.password}@127.0.0.1:{port}"
    return urlunsplit(parts._replace(netloc=netloc))


@contextmanager
def database(trial: str) -> Iterator[str]:
    """A database of the trial's own on the server (`e3trials_<trial>_<hex>`), dropped at the
    end whatever is still connected to it. Yields its name."""
    name = f"e3trials_{trial}_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(DIRECT, autocommit=True) as admin:
        for tried in range(20):
            try:
                admin.execute(f'CREATE DATABASE "{name}"')
                break
            except psycopg.errors.ObjectInUse:  # another database being made from the template
                time.sleep(0.5 + tried * 0.1)
    try:
        yield name
    finally:
        with psycopg.connect(DIRECT, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def urls(name: str) -> dict[str, str]:
    """The trial database `name` by each route."""
    return {route: with_database(url, name) for route, url in ROUTES.items()}


def pct(values: Sequence[float], p: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    k = min(len(ordered) - 1, max(0, round(p / 100 * (len(ordered) - 1))))
    return ordered[k]


def summary(values_ms: Sequence[float]) -> dict[str, float]:
    if not values_ms:
        return {"n": 0}
    return {
        "n": len(values_ms),
        "p50": round(statistics.median(values_ms), 3),
        "p95": round(pct(values_ms, 95), 3),
        "p99": round(pct(values_ms, 99), 3),
        "max": round(max(values_ms), 3),
    }


def say(trial: str, case: str, ok: bool | None, **figures: Any) -> dict[str, Any]:
    """One result line, JSON, with the load it was taken at."""
    line = {"trial": trial, "case": case, "ok": ok, "load": load(), **figures}
    print(json.dumps(line, default=str), flush=True)
    return line
