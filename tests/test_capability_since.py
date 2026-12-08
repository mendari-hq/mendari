# SPDX-License-Identifier: Apache-2.0
"""`capability_since` stays an exclusive session (E3 batch 4): two instances switching one
environment's served version at once, one of them with a clock an hour behind, never record a
time that goes back. Each new version's time is later than every time recorded before it, and
each instance's answers never go back either."""

from __future__ import annotations

import itertools
import subprocess
import sys
from pathlib import Path

from mendari import AuditStore
from tests.conftest import postgres_target

ROOT = Path(__file__).resolve().parents[1]
CALLS = 25
# One instance: it serves its own version, again and again, each call a switch from the other's.
INSTANCE = """
import sys
import time
from datetime import UTC, datetime, timedelta

sys.path.insert(0, sys.argv[1])
from mendari import AuditStore
from mendari.core import clock

url, version, behind = sys.argv[2], sys.argv[3], float(sys.argv[4])
skewed = lambda: datetime.now(UTC) - timedelta(seconds=behind)
with clock.override(utc=skewed, monotonic=time.monotonic), AuditStore(url) as store:
    print("ready", flush=True)
    sys.stdin.readline()  # both start switching together, however slow their start
    for _ in range(int(sys.argv[5])):
        store._capability_since.clear()  # a new process each call, as far as it knows
        print(store.capability_since("fhir", version), flush=True)
"""


def test_two_instances_switching_versions_never_record_a_time_that_goes_back() -> None:
    with postgres_target() as url:
        AuditStore(url).close()  # the schema, made once before the two start
        instances = [
            subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    INSTANCE,
                    str(ROOT / "src"),
                    url,
                    version,
                    behind,
                    str(CALLS),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
            for version, behind in (("v-a", "0"), ("v-b", "3600"))
        ]
        for instance in instances:
            assert instance.stdout is not None
            assert instance.stdout.readline().strip() == "ready"
        for instance in instances:  # the go, once both are open
            assert instance.stdin is not None
            instance.stdin.write("go\n")
            instance.stdin.flush()
        answers = []
        for instance in instances:
            out, _ = instance.communicate(timeout=120)
            assert instance.returncode == 0
            answers.append(out.split())
        with AuditStore(url) as store, store._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT version, since FROM capability_versions WHERE environment = ?", ("fhir",)
            )
    # Every answer is a time recorded, and each instance's answers never go back.
    recorded = {str(row["since"]) for row in rows}
    for given in answers:
        assert len(given) == CALLS
        assert set(given) <= recorded
        assert given == sorted(given), given
    # Recorded times are distinct, and in time order each is another version than the one
    # before it: a switch, never a time before the one it replaced.
    ordered = sorted(rows, key=lambda row: str(row["since"]))
    assert len(recorded) == len(rows)
    assert all(a["version"] != b["version"] for a, b in itertools.pairwise(ordered))
    assert len(rows) > 2  # the two instances did switch back and forth
