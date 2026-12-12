# SPDX-License-Identifier: Apache-2.0
"""Bounded reads of the fixture. Scratch sort runs hold only fixed-size row digests."""

from __future__ import annotations

import hashlib
import heapq
import tempfile
from collections.abc import Iterable, Iterator, Sequence
from contextlib import ExitStack, closing
from itertools import islice
from pathlib import Path
from typing import Any, BinaryIO

from mendari.core.db import _pg_sql
from tests.support.bench_data import JSON

RUN_SIZE = 16_384
FAN_IN = 16
_WIDTH = hashlib.sha256().digest_size


def stream(db: Any, sql: str, params: Sequence[Any] = ()) -> Iterator[JSON]:
    """Stay in the caller's snapshot. A regular psycopg cursor buffers the entire result."""
    if db.kind == "postgres":
        with closing(db.connection.cursor(name="e7_scan")) as cursor:
            cursor.itersize = 256
            cursor.execute(_pg_sql(sql, bool(params)), params)
            yield from cursor
    else:
        with closing(db.connection.execute(sql, params)) as rows:
            for row in rows:
                yield dict(row)


def list_digest(items: Iterable[bytes]) -> str:
    """Hash an ordered JSON list of already canonical items, including duplicates."""
    result = hashlib.sha256(b"[")
    for n, item in enumerate(items):
        if n:
            result.update(b",")
        result.update(item)
    result.update(b"]")
    return result.hexdigest()


def _read(file: BinaryIO) -> Iterator[bytes]:
    while value := file.read(_WIDTH):
        if len(value) != _WIDTH:
            raise ValueError("partial digest")
        yield value


def _merge(paths: Sequence[Path]) -> Iterator[bytes]:
    with ExitStack() as stack:
        yield from heapq.merge(*(_read(stack.enter_context(p.open("rb"))) for p in paths))


def _finish(values: Iterable[bytes], count: int) -> tuple[int, str]:
    seen = 0

    def items() -> Iterator[bytes]:
        nonlocal seen
        for value in values:
            seen += 1
            yield b'"' + value.hex().encode("ascii") + b'"'

    digest = list_digest(items())
    if seen != count:
        raise ValueError("missing digests")
    return count, digest


def sorted_hashes(
    hashes: Iterable[str], scratch: Path, *, run_size: int = RUN_SIZE, fan_in: int = FAN_IN
) -> tuple[int, str]:
    """The old digest(encoded(sorted(hashes))) and row count, independent of scan order.

    Binary sort order is the same as lower-case hexadecimal order. Number the runs so
    that neither an array of all their paths nor a file descriptor per run is needed.
    """
    if run_size < 1 or fan_in < 2:
        raise ValueError("invalid sort bounds")
    values = map(bytes.fromhex, hashes)
    with tempfile.TemporaryDirectory(dir=scratch, prefix="digests-") as directory:
        root = Path(directory)
        count = runs = 0
        while batch := sorted(islice(values, run_size)):
            if any(len(value) != _WIDTH for value in batch):
                raise ValueError("wrong digest width")
            if not runs and len(batch) < run_size:
                return _finish(batch, len(batch))
            with (root / f"0-{runs}").open("xb") as output:
                output.writelines(batch)
            count += len(batch)
            runs += 1

        level = 0
        while runs > fan_in:
            merged = 0
            for start in range(0, runs, fan_in):
                paths = [root / f"{level}-{i}" for i in range(start, min(start + fan_in, runs))]
                with (root / f"{level + 1}-{merged}").open("xb") as output:
                    output.writelines(_merge(paths))
                for path in paths:
                    path.unlink()
                merged += 1
            runs = merged
            level += 1
        return _finish(_merge([root / f"{level}-{i}" for i in range(runs)]), count)
