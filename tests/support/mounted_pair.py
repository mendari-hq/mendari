# SPDX-License-Identifier: Apache-2.0
"""Offline reconciliation of two complete mounted fixture reports at one revision."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from tests.support.bench_data import JSON, MAX_BYTES, PROFILES, digest, encoded
from tests.support.bench_mounted import validate_report


def _unique(pairs: list[tuple[str, Any]]) -> JSON:
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("repeated report field")
    return row


def read(path: Path) -> JSON:
    with path.open("rb") as source:
        raw = source.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("oversized report")
    result = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(result, dict):
        raise ValueError("expected one report")
    return result


def compare(sqlite: JSON, postgres: JSON) -> JSON:
    """Check both source identities and every fixture field before summarizing."""
    observations = {}
    for backend, report in (("sqlite", sqlite), ("postgres", postgres)):
        validate_report(report)
        if report["backend"] != backend or report["machine"]["dirty"]:
            raise ValueError("unmatched backend or uncommitted sources")
        if report["machine"]["commit"] != sqlite["machine"]["commit"] or any(
            encoded(report[k]) != encoded(sqlite[k])
            for k in ("recipe", "recipe_version", "sources", "fixture")
        ):
            raise ValueError("different inputs or resulting fixture")
        jobs = report["measurements"]
        verified = jobs["verify"]
        observations[backend] = {
            "report_sha256": digest(encoded(report)),
            "database_bytes": jobs["seed"]["storage"]["database_bytes"],
            "peak_scratch_bytes": report["observed"]["peak_scratch_bytes"],
            "measured_jobs": len(jobs),
            **{
                store: {
                    "events": verified[store]["verified_events"],
                    "leaves": verified[store]["signed_leaves"],
                    "rows_sha256": report["fixture"][store]["rows_sha256"],
                }
                for store in PROFILES
            },
            "notes": {
                k: verified["engine"]["notes"][k] for k in ("checked", "erased", "unchecked")
            },
        }
    fixture = sqlite["fixture"]
    return {
        "format": "mendari.mounted-comparison/1",
        "qualifying": False,
        "revision": sqlite["machine"]["commit"],
        "fixture_sha256": fixture["sha256"],
        "tables": fixture["tables"],
        "columns": fixture["columns"],
        "engine_seed": sqlite["recipe"]["engine_seed"],
        "registry_seed": sqlite["recipe"]["registry_seed"],
        "observations": observations,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sqlite", type=Path)
    parser.add_argument("postgres", type=Path)
    args = parser.parse_args()
    try:
        report = compare(read(args.sqlite), read(args.postgres))
    except (OSError, KeyError, ValueError, TypeError, RecursionError, OverflowError):
        raise SystemExit("no comparison, incomplete or inconsistent mounted evidence") from None
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
