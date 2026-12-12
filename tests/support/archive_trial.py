# SPDX-License-Identifier: Apache-2.0
"""Measure a synthetic hosted export and offline recovery. No network or AWS resources.

Build verifiers/log first, then run e.g.
    uv run python -m tests.support.archive_trial --events 100000 --organizations 64
The SQLite store and recovered files are temporary. The bucket holds every version
in memory. Elapsed times describe local computation, not S3 latency or throughput.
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

from mendari.core.audit import AuditStore
from mendari.core.log.hosted import Archive
from mendari.core.log.integrator import MAX_EVENTS, Integrator
from mendari.core.log.s3 import Object
from tests.support.log_tables import trusted
from tests.test_hosted_archive import MAPPING_KEY, Bucket
from tests.test_log_export import CLI, NODE, entry_file
from tests.test_log_integrator import KEY, NEXT


class Metered(Bucket):
    def __init__(self) -> None:
        super().__init__()
        self.gets = 0

    def get(self, path: str, *, limit: int) -> Object | None:
        with self.lock:
            self.gets += 1
        return super().get(path, limit=limit)


def trial(events: int, organizations: int) -> dict[str, Any]:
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
            if not signer.turn(heartbeat=True).signed:
                raise RuntimeError("missing heartbeat")
            integrated = time.monotonic()
            writer = Archive(bucket, root, mapping_key=MAPPING_KEY)
            writer.bootstrap()
            pub = writer.publish(db)
            if pub.more or pub.size != events + 2:
                raise RuntimeError("incomplete archive")
            published = time.monotonic()
        gets = bucket.gets
        recovered = Archive(bucket, root, mapping_key=MAPPING_KEY).restore(folder / "copy")
        if (recovered.heads, recovered.leaves, recovered.streams) != (
            pub.heads,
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
        return {
            "events": events,
            "organizations": organizations,
            "heads": pub.heads,
            "objects": len(bucket.objects),
            "puts": len(bucket.writes),
            "gets": gets,
            "restore_gets": bucket.gets - gets,
            "bytes": sum(len(v.data) for versions in bucket.objects.values() for v in versions),
            "db_seconds": round(integrated - start, 2),
            "publish_seconds": round(published - integrated, 2),
            "reconstruct_verify_seconds": round(verified - published, 2),
            "independent_verify_seconds": round(time.monotonic() - verified, 2),
            "independent": node.stdout.strip(),
            "load_before": load,
            "load_after": os.getloadavg()[0],
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", type=int, default=10000)
    parser.add_argument("--organizations", type=int, default=4)
    args = parser.parse_args()
    print(json.dumps(trial(args.events, args.organizations), sort_keys=True))
