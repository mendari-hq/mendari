# SPDX-License-Identifier: Apache-2.0
"""Explicit engineering CLI. The development program never accepts these sizes."""

from __future__ import annotations

import argparse
import os
from collections.abc import Sequence
from typing import Never

from tests.support import bench_data as bench
from tests.support.bench_scale_limits import Limits

CONTAINERS = ("MENDARI_TEST_DATABASE_URL", "MENDARI_TEST_POOLER_URL")


class _Arguments(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        super().error("invalid engineering arguments (see --help)")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _Arguments(
        description="E7 local synthetic engineering only. No qualifying result or existing target.",
        allow_abbrev=False,
    )
    parser.add_argument("--profile", choices=bench.PROFILES, required=True)
    parser.add_argument("--backend", choices=bench.BACKENDS, required=True)
    parser.add_argument("--events", type=int, choices=bench.ScaleRecipe.sizes, required=True)
    parser.add_argument("--seed", type=int, default=41)
    parser.add_argument(
        "--typescript",
        action="store_true",
        help="always enabled for engine, unavailable on registry",
    )
    parser.add_argument(
        "--pooled",
        action="store_true",
        help="engine on Postgres: the grid through PgBouncer too, in databases of this run's own "
        f"on the two disposable test containers that {' and '.join(CONTAINERS)} name",
    )
    parser.add_argument("--rss-mib", type=int, required=True, help="worker group RSS stop")
    parser.add_argument("--scratch-mib", type=int, required=True, help="total scratch allowance")
    parser.add_argument("--reserve-mib", type=int, required=True, help="minimum free disk space")
    parser.add_argument("--worker-seconds", type=int, required=True, help="per-worker wall limit")
    args = parser.parse_args(argv)
    if args.typescript and args.profile != "engine":
        parser.error("only engines export logs")
    borrowed = None
    if args.pooled:
        if args.profile != "engine" or args.backend != "postgres":
            parser.error("only engines on Postgres have a pooled path")
        # Asked for by name, so these two are read and taken away. Any other is still refused.
        given = [os.environ.pop(name, "") for name in CONTAINERS]
        try:
            borrowed = bench.Borrowed(*given)
        except ValueError:
            borrowed = None
        if borrowed is None or not borrowed.pooler:
            parser.exit(2, f"--pooled needs {' and '.join(CONTAINERS)}, both on this machine.\n")
    if any(key.startswith(bench.SETTINGS) for key in os.environ):
        parser.exit(2, "Refusing inherited deployment or database settings. Use a clean shell.\n")
    try:
        recipe = bench.ScaleRecipe(args.profile, args.events, args.seed)
        limits = Limits(args.rss_mib, args.scratch_mib, args.reserve_mib, args.worker_seconds)
    except ValueError:
        parser.error("invalid seed or limit")
    report = bench.run(
        recipe,
        args.backend,
        typescript=args.profile == "engine",
        limits=limits,
        borrowed=borrowed,
    )
    print(bench.encoded(report).decode())
    return int(bool(report["failed"]))
