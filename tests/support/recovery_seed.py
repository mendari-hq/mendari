# SPDX-License-Identifier: Apache-2.0
"""The recovery drill's fixture, made inside the engine's own image: synthetic decisions of two
organizations recorded by the bundled demo agent until the audit trail holds `EVENTS`.

    python recovery_seed.py EVENTS      prints: <events> <organizations>
"""

from __future__ import annotations

import os
import sys
from concurrent.futures import ThreadPoolExecutor

from mendari.core import tenancy
from mendari.core.agent import load_agent
from mendari.core.audit import AuditStore
from mendari.core.decision import Decision
from mendari.core.phi import phi_policy
from mendari.core.reference import bundled_dir

ORGANIZATIONS = ("default", "second-clinic")


def main(events: int) -> None:
    bundled = bundled_dir()
    assert bundled is not None
    with AuditStore(os.environ["DATABASE_URL"], phi=phi_policy()) as store:
        agent = Decision(load_agent(bundled / "portal-message-agent"), store=store)

        def decide(n: int) -> str:
            with tenancy.acting_for(ORGANIZATIONS[n % 2], "synthetic"):
                made = agent.decide(
                    {"message": {"body": f"I would like to book a visit. (seed {n})"}}
                )
            return made.id

        made = store.verify()["events"]
        with ThreadPoolExecutor(4) as pool:
            # Two events a decision: it, and the action it proposes.
            while (left := events - made) > 3 or left == 2:
                pairs = (left - 3 * (left % 2)) // 2
                list(pool.map(decide, range(made, made + min(pairs, 2000))))
                made = store.verify()["events"]
        if made < events:
            with tenancy.acting_for(ORGANIZATIONS[0], "synthetic"):
                store.record_feedback(decide(0), rating="up", reporter="synthetic")  # 3 events
        print(store.verify()["events"], len(ORGANIZATIONS))


if __name__ == "__main__":
    main(int(sys.argv[1]))
