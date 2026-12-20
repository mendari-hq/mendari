# SPDX-License-Identifier: Apache-2.0
"""Count what one scheduled run asks of a hosted archive as its history grows. No network.

    uv run python -m tests.support.archive_growth --events 90 --heads 100,500,1000,2000

The bucket is in memory. A run is the job's own sequence on a cold process: the identity, what is
outstanding, one signature, one publication, then a slice of the full check, counted apart.
`--forgetful` keeps nothing between runs, which is what each run did before `archive_checks`.
"""

from __future__ import annotations

import argparse
import json
import time
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from mendari import log_format as fmt
from mendari.core.audit import AuditStore
from mendari.core.log.archive_checks import Memory
from mendari.core.log.hosted import Archive
from mendari.core.log.integrator import Integrator
from tests.support.archive_trial import Metered
from tests.support.log_tables import trusted
from tests.test_hosted_archive import MAPPING_KEY
from tests.test_log_integrator import KEY, chained

ROW = "log.archive." + "a" * 64 + ".checks"
BOX = AESGCM(bytes(32))
ORGS = ("first", "second", "third", None)


def memory(store: AuditStore) -> Memory:
    return Memory(store, ROW, BOX)


def scheduled(
    store: AuditStore, bucket: Metered, root: fmt.TrustEntry, *, kept: bool = True
) -> dict[str, Any]:
    """One run with a head to sign, as `server/archive_job.py` makes it."""
    before, started = bucket.counts(), time.monotonic()
    archive = Archive(bucket, root, mapping_key=MAPPING_KEY, memory=memory(store) if kept else None)
    archive.bootstrap()
    if archive.awaiting_publication(store):
        assert not archive.publish(store).more
    assert Integrator(store, KEY, anchor=archive.anchor).turn(heartbeat=True).signed
    published = archive.publish(store)
    assert published.heads == 1 and not published.more
    ran: dict[str, Any] = {**bucket.since(before), "seconds": round(time.monotonic() - started, 3)}
    if kept:
        before = bucket.counts()
        checks = archive.check(store)
        ran["check"] = bucket.since(before)
        ran["complete"] = checks.sweep is None
    return ran


def grown(
    store: AuditStore, target: str, heads: list[int], events: int, *, kept: bool = True
) -> Iterator[tuple[int, dict[str, Any]]]:
    """The run after each number of past heads, the heads between published in one catch-up."""
    signer, bucket = Integrator(store, KEY), Metered()
    made, root = 0, None
    for past in heads:
        while made < past:
            chained(store, events, orgs=ORGS)
            assert signer.turn(heartbeat=True).signed
            made += 1
        root = root or trusted(target, KEY)
        archive = Archive(
            bucket, root, mapping_key=MAPPING_KEY, memory=memory(store) if kept else None
        )
        archive.bootstrap()
        assert not archive.publish(store).more
        chained(store, events, orgs=ORGS)
        yield past, scheduled(store, bucket, root, kept=kept)
        made += 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", type=int, default=90)
    parser.add_argument("--heads", default="100,500,1000,2000")
    parser.add_argument("--forgetful", action="store_true")
    args = parser.parse_args()
    with TemporaryDirectory() as folder:
        path = str(Path(folder) / "synthetic.db")
        with AuditStore(path) as db:
            points = [int(n) for n in args.heads.split(",")]
            for count, ran in grown(db, path, points, args.events, kept=not args.forgetful):
                print(count, json.dumps(ran, sort_keys=True), flush=True)
