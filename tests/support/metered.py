# SPDX-License-Identifier: Apache-2.0
"""A metered provider: the demo agent's live agent service answering with the usage of each call
(tokens and a price), as a paid model's service does, so that each decision's record writes a
priced row of the usage ledger (`usage_ledger`: today, the organization, provider type `agent`,
purpose `decision`), and a decision that cannot be recorded writes its usage in a session of its
own (`AuditStore.add_usage`, ADR-0029).

The canned agent the demo runs on by default calls nothing and so counts nothing: no row of the
ledger is written for it. A live service's call is counted, priced or not; this one's is priced,
so that the ledger's every column moves, as a paid deployment's does. Used by the round trips'
scenarios (`tests/test_round_trips.py`, `METERED` and `UNRECORDED`) and by the benchmark's agent
service (`scripts/bench_chain.py`). Synthetic figures only.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# What each call reports: a few hundred tokens in and a few dozen out, priced.
USAGE: Mapping[str, Any] = {"input_tokens": 412, "output_tokens": 38, "cost_usd": 0.0021}
# The provider type its calls are counted under, as a live agent service's are.
PROVIDER_TYPE = "agent"


def metered(answer: Mapping[str, Any]) -> dict[str, Any]:
    """An agent service's answer with the usage of its call (`USAGE`)."""
    return {**answer, "usage": dict(USAGE)}


def ledger_counts(rows: list[dict[str, Any]], org: str = "default") -> tuple[int, int]:
    """The calls and the priced calls the usage ledger holds for the stub's decisions of `org`
    (`AuditStore.usage_ledger`'s rows)."""
    mine = [
        row
        for row in rows
        if row["org"] == org
        and row["provider_type"] == PROVIDER_TYPE
        and row["purpose"] == "decision"
    ]
    return sum(row["calls"] for row in mine), sum(row["priced_calls"] for row in mine)
