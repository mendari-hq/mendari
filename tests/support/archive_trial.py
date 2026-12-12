# SPDX-License-Identifier: Apache-2.0
"""Measure a synthetic hosted export and offline recovery. No network or AWS resources.

Build verifiers/log first, then run e.g.
    uv run python -m tests.support.archive_trial --events 100000 --organizations 64
The SQLite store and recovered files are temporary. The bucket holds every version
in memory. Measure publication through a cold heartbeat, then a separate idle
retry and restore. An optional time limit applies to each growth invocation.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from mendari.core import clock
from mendari.core.audit import AuditStore
from mendari.core.log.hosted import Archive, Published
from mendari.core.log.integrator import MAX_EVENTS, Integrator
from mendari.core.log.s3 import Object
from tests.support.log_tables import trusted
from tests.test_hosted_archive import MAPPING_KEY, Bucket
from tests.test_log_export import CLI, NODE, entry_file
from tests.test_log_integrator import KEY, NEXT


class Metered(Bucket):
    """Count bucket calls and returned object bodies, including each repeated read."""

    def __init__(self) -> None:
        super().__init__()
        self.gets = 0
        self.read_bytes = 0
        self.lists = 0

    def get(self, path: str, *, limit: int) -> Object | None:
        item = super().get(path, limit=limit)
        with self.lock:
            self.gets += 1
            if item is not None:
                self.read_bytes += len(item.data)
        return item

    def list_heads(self, *, after: str | None = None, limit: int = 100) -> list[str]:
        self.lists += 1
        return super().list_heads(after=after, limit=limit)

    def later_progress(self, after: str) -> bool:
        self.lists += 1
        return super().later_progress(after)

    def counts(self) -> dict[str, int]:
        return {
            "gets": self.gets,
            "read_bytes": self.read_bytes,
            "lists": self.lists,
            "puts": len(self.writes),
        }

    def since(self, before: dict[str, int]) -> dict[str, int]:
        return {key: count - before[key] for key, count in self.counts().items()}


def catch_up(
    db: AuditStore,
    bucket: Metered,
    root: Any,
    seconds: float | None,
) -> tuple[Published, list[dict[str, Any]]]:
    """A fresh publisher per invocation. Require observable progress on every restart."""
    turns: list[dict[str, Any]] = []
    while True:
        started = clock.monotonic()
        before = bucket.counts()
        writer = Archive(
            bucket, root, mapping_key=MAPPING_KEY, until=started + seconds if seconds else None
        )
        writer.bootstrap()
        current = writer.publish(db)
        counts = bucket.since(before)
        turns.append(
            {
                **counts,
                "heads": current.heads,
                "size": current.size,
                "more": current.more,
                "seconds": round(clock.monotonic() - started, 3),
            }
        )
        if not current.more:
            # An expired write acknowledgement may leave a real checkpoint
            # out of the per-invocation counters. Compare recovery with the
            # fixed signed history rather than the count of timely replies.
            with db._db.snapshot() as session:
                count = session.one("SELECT COUNT(*) AS heads FROM log_heads")
            assert count is not None
            return Published(int(count["heads"]), False, current.size, current.time), turns
        if not counts["puts"] or len(turns) > 1000:
            raise RuntimeError("publication cannot make progress within the invocation budget")


def trial(events: int, organizations: int, *, invocation_s: float | None = None) -> dict[str, Any]:
    """Interleave tenants, rotate in the second batch and finish with a heartbeat."""
    if NODE is None or not CLI.exists():
        raise ValueError("build the independent TypeScript verifier first")
    if events <= MAX_EVENTS or not 1 <= organizations <= events:
        raise ValueError("need two batches and at least one event per organization")
    with TemporaryDirectory() as temp:
        folder = Path(temp)
        target = str(folder / "synthetic.db")
        bucket = Metered()
        load = os.getloadavg()[0]
        start = time.monotonic()
        with AuditStore(target) as db:
            root = trusted(target, KEY)
            entry = entry_file(target, folder)
            signer = Integrator(db, KEY, NEXT)
            for first in range(0, events, MAX_EVENTS):
                entries = [
                    ("notice", {"org": f"tenant-{i % organizations}", "version": f"v{i}"})
                    for i in range(first, min(events, first + MAX_EVENTS))
                ]
                with db._db.session(exclusive=True) as held:
                    db._append_many(held, "notice.acknowledged", entries)
                result = signer.turn(introduce=first == MAX_EVENTS)
                if not result.signed or result.alert:
                    raise RuntimeError("incomplete signing trial")
            integrated = time.monotonic()
            pub, turns = catch_up(db, bucket, root, invocation_s)
            if pub.more or pub.size != events + 2:
                raise RuntimeError("incomplete archive")
            grown = time.monotonic()
            growth = bucket.counts()
            if not signer.turn(heartbeat=True).signed:
                raise RuntimeError("missing heartbeat")
            signed = time.monotonic()
            cold = Archive(bucket, root, mapping_key=MAPPING_KEY)
            cold.bootstrap()
            beat = cold.publish(db)
            if beat.more or beat.heads != 1 or beat.size != pub.size or beat.time == pub.time:
                raise RuntimeError("incomplete heartbeat")
            published = time.monotonic()
            heartbeat = bucket.since(growth)
            total = bucket.counts()
            again = Archive(bucket, root, mapping_key=MAPPING_KEY)
            again.bootstrap()
            idle = again.publish(db)
            idle_counts = bucket.since(total)
            if (
                idle.more
                or idle.heads
                or (idle.size, idle.time) != (beat.size, beat.time)
                or idle_counts["puts"]
            ):
                raise RuntimeError("unexpected work on idle retry")
            finished = time.monotonic()
        before_restore = bucket.counts()
        restoring = time.monotonic()
        recovered = Archive(bucket, root, mapping_key=MAPPING_KEY).restore(folder / "copy")
        if (recovered.heads, recovered.leaves, recovered.streams) != (
            pub.heads + beat.heads,
            pub.size,
            organizations,
        ):
            raise RuntimeError("different recovered history")
        verified = time.monotonic()
        node = subprocess.run(
            [NODE, str(CLI), "verify-dir", str(folder / "copy"), "--entry", str(entry)],
            capture_output=True,
            text=True,
            timeout=600,
            check=True,
        )
        restore = bucket.since(before_restore)
        return {
            "events": events,
            "invocation_s": invocation_s,
            "growth": turns,
            "organizations": organizations,
            "heads": recovered.heads,
            "objects": len(bucket.objects),
            **total,
            "heartbeat": {**heartbeat, "seconds": round(published - signed, 3)},
            "idle": {**idle_counts, "seconds": round(finished - published, 3)},
            "restore_gets": restore["gets"],
            "restore_lists": restore["lists"],
            "restore_read_bytes": restore["read_bytes"],
            "bytes": sum(len(v.data) for versions in bucket.objects.values() for v in versions),
            "db_seconds": round(integrated - start + signed - grown, 2),
            "publish_seconds": round(grown - integrated + published - signed, 2),
            "reconstruct_verify_seconds": round(verified - restoring, 2),
            "independent_verify_seconds": round(time.monotonic() - verified, 2),
            "independent": node.stdout.strip(),
            "load_before": load,
            "load_after": os.getloadavg()[0],
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", type=int, default=10000)
    parser.add_argument("--organizations", type=int, default=4)
    parser.add_argument("--invocation-seconds", type=float)
    args = parser.parse_args()
    if args.invocation_seconds is not None and not 0 < args.invocation_seconds <= 240:
        parser.error("invocation seconds must be positive and at most 240")
    print(
        json.dumps(
            trial(args.events, args.organizations, invocation_s=args.invocation_seconds),
            sort_keys=True,
        )
    )
