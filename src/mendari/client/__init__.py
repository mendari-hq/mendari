# SPDX-License-Identifier: Apache-2.0
"""`mendari.client`: Mendari's API for the code that runs agents' actions (ADR-0037, section 7).

    from mendari.client import Client

    with Client("https://mendari.example.org", token=api_key) as mendari:
        decided = mendari.decide("acme/triage", {"message": "..."}).body
        mendari.run_action(decided, "assign_queue", lambda effect_key: queue.put(effect_key))

- **Every mutating call carries an idempotency key**, made for each logical call (or the
  caller's, `key=`) and kept across every try: the transport is `mendari.retrying.Retrying`,
  which asks a keyed call again after a lost answer, a `503`, a `429` or a `409` for a key in
  progress, until its deadline (`DEADLINE_S`, longer than the longest lease), never after any
  other `4xx`. A resend is answered from the first: `Answer.replayed`, and what the replay does
  not carry (`Answer.unavailable`), as data, never as an error.
- **Release tokens** (`mendari.release/1`) are checked with `mendari.release_format` against the
  deployment's published key set, pinned on first use; a key it does not know is accepted only
  through introductions from one it pins. Once tokens were seen, a released answer without one is
  refused (`ReleaseDowngraded`); a replay's `not_replayed` token is followed by a fresh ask.
- **`run_action`** authorizes, checks the token, takes an online action's start, calls the
  runner's own `effect(effect_key=<action id>)` and sends the receipt. The client calls only that
  callable, in the runner's process: Mendari's server runs no effect (ADR-0023).

It imports nothing of Mendari but `mendari.retrying` and `mendari.release_format`, which stand
alone too (`pyproject.toml`'s import contracts), on httpx and pyca/cryptography.
"""

from __future__ import annotations

from mendari.client._client import OPERATIONS, Answer, CallFailed, Client, Ran
from mendari.client._releases import ReleaseDowngraded, Releases, entry_of
from mendari.release_format import ReleaseRefused, Trusted
from mendari.retrying import DEADLINE_S, new_key

__all__ = [
    "DEADLINE_S",
    "OPERATIONS",
    "Answer",
    "CallFailed",
    "Client",
    "Ran",
    "ReleaseDowngraded",
    "ReleaseRefused",
    "Releases",
    "Trusted",
    "entry_of",
    "new_key",
]
