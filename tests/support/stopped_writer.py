# SPDX-License-Identifier: Apache-2.0
"""A process that writes one table outside the chain's lock and stops itself (`SIGSTOP`) at the
fail point after its write left: after its statement (`db.statement.after`, a statement of its
own whose `COMMIT` follows in another round trip) or after its write and its `COMMIT` left
together (`db.commit.sent`); `hub_site_nonces_opened` before them, once its opening was read
(`db.statement.before` of its delete: nothing of the delete sent). `job_keep` is
`usage_ledger` written by a job's slice (`JobStore._keep`: its cases and its usage in its last
round trip, with its `COMMIT`).
`tests/test_no_wait_under_lock.py` runs it, and reads `stopping` on its output before it looks
at what the stopped process holds.

    python tests/support/stopped_writer.py SRC TARGET TABLE [HEX]

`SRC` is the `src` folder whose `mendari` it imports (this tree's, or another release's), so it
imports nothing of it before that folder is first on its path. `HEX`: the bytes a blob's write
keeps, in hexadecimal; for `job_keep`, the id of the job (organization `org-a`, claimed `c`).
It prints `done` if it is let go and its write ends."""

from __future__ import annotations

import hashlib
import os
import signal
import sys
from typing import Any


def main(src: str, target: str, table: str, hexed: str = "") -> None:
    sys.path.insert(0, src)
    from mendari.core import failpoints, tenancy

    # What the stopped statement says: its table, or for a table other statements of an open
    # name too, its write's own words.
    needle = {
        "settings": "INTO settings",
        "idempotency_parts": "INSERT INTO idempotency_parts",
        "users": "UPDATE users",
        "job_keep": "usage_ledger",
        "hub_idempotency": "DELETE FROM hub_idempotency ",
        "hub_site_nonces": "DELETE FROM hub_site_nonces",
        "hub_site_nonces_opened": "DELETE FROM hub_site_nonces",
    }.get(table, table)

    def stop(name: str, context: Any) -> None:
        sent = context.get("sql") or getattr(context.get("session"), "last_sql", "") or ""
        if needle in str(sent):
            print("stopping", flush=True)
            os.kill(os.getpid(), signal.SIGSTOP)

    data = bytes.fromhex(hexed)
    sha = hashlib.sha256(data).hexdigest()
    after = {"db.statement.after": stop, "db.commit.sent": stop}
    opened = {"db.statement.before": stop}  # its opening read, nothing of its write sent
    with failpoints.install(opened if table == "hub_site_nonces_opened" else after):
        if table == "usage_ledger":
            from mendari.core.audit import AuditStore
            from mendari.providers.base import Metered

            calls = Metered(calls=1, priced=1, input_tokens=7, output_tokens=3, cost_usd=0.0013)
            with AuditStore(target) as store, tenancy.acting_for("org-a"):
                store.add_usage("decision", {"agent": calls})
        elif table == "job_keep":  # a slice's cases and what its calls used (`_keep`)
            from mendari.core.agent_store import AgentStore
            from mendari.core.audit import AuditStore
            from mendari.evals import store_jobs
            from mendari.providers.base import Metered

            calls = Metered(calls=1, priced=1, input_tokens=7, output_tokens=3, cost_usd=0.0013)
            line = {"case_sha256": "1" * 64, "outcome": "AUTO"}
            whole = store_jobs._Whole([line], {"ledger": 1}, [1], ["case"])
            with AuditStore(target) as store:
                jobs = store_jobs.JobStore(
                    AgentStore(store),
                    served=dict,
                    decision_for=lambda *_: None,  # type: ignore[arg-type]
                )
                jobs._keep("org-a", data.decode(), "c", 0, whole, {"agent": calls})
        elif table == "idempotency_parts":
            from mendari.core.audit import AuditStore
            from mendari.core.idempotency import KeyScope

            names = tuple(f"00000000-0000-4000-8000-{i:012d}" for i in (1, 2))
            with AuditStore(target) as store:
                store.idempotency.reserve(
                    KeyScope("org-a", "principal-a"),
                    "k" * 64,
                    fingerprint="f" * 64,
                    route="POST /cds-services/{service_id}",
                    result_kind="decisions",
                    ids=names,
                    part_ids=names,
                    lease_s=60,
                )
        elif table == "idempotency_keys":  # a request's reservation of its key (ADR-0037)
            from mendari.core.audit import AuditStore
            from mendari.core.idempotency import KeyScope

            with AuditStore(target) as store:
                store.idempotency.reserve(
                    KeyScope("org-a", "principal-a"),
                    "k" * 64,
                    fingerprint="f" * 64,
                    route="POST /api/holds",
                    result_kind="hold",
                    ids=("h0000001",),
                    lease_s=30.0,
                )
        elif table == "store_files":
            from mendari.core.agent_store import AgentStore
            from mendari.core.audit import AuditStore

            with AuditStore(target) as store:
                AgentStore(store)._keep_files({sha: data})
        elif table == "hub_idempotency":
            from mendari.hub.registry import RegistryStore

            with RegistryStore(target) as registry:
                registry.purge_keys(timeout_s=10.0)
        elif table == "hub_archives":
            from mendari.hub.registry import RegistryStore

            with RegistryStore(target) as registry:
                registry._keep_archive(sha, data)
        elif table in ("hub_site_nonces", "hub_site_nonces_opened"):  # `_forget_nonces`
            from mendari.hub.registry import RegistryStore

            with RegistryStore(target) as registry:
                registry._forget_nonces()
        elif table == "users":  # a sign-in keeping a recorded person current
            from mendari.core.audit import AuditStore

            with AuditStore(target) as store:
                store.record_user(
                    issuer="https://idp.example.org", subject="p", email="p@example.org", name="P"
                )
        elif table == "settings":  # an open under `encrypt` marking the database and its keys
            from mendari.core.audit import AuditStore
            from mendari.core.phi import PhiPolicy

            keys = PhiPolicy(mode="encrypt", key=os.urandom(32), hash_key=os.urandom(32))
            AuditStore(target, phi=keys).close()
        else:
            raise SystemExit(f"no writer of {table}")
    print("done", flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
