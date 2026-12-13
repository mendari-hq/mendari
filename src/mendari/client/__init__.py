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
- **Evaluations.** `evaluate(agent_id, dataset, limit=20)` recovers a committed report and
  comparison on a resend. Its default retry deadline is ten minutes. A refusal marked
  `paid_again` raises `CallFailed` and needs a deliberate retry.
- **FHIR decisions.** `decide_fhir(agent_id, data)` returns the JSON decision and Task
  with the decision's receipt. `fhir_decide(agent_id, bundle, version=..., focus=...)`
  sends Parameters and returns a collection Bundle. Its OperationOutcome issues describe
  omissions. Both calls keep one key through a cut while reading the answer.
- **SMART decisions.** `smart_decide(agent_id, focus, launch_cookie=..., launch_id=...)`
  pins one existing EHR launch. Only that request carries the launch cookie. A replay
  needs the same live session and carries the original decision and receipt without a salt.
- **CDS hooks.** `cds_invoke(service_id, request)` keeps the same body and key.
  A registered client supplies `assertion=` to sign a fresh JWT per attempt.
  Inspect the cards for a partial warning before starting new work.
- **Release tokens** (`mendari.release/1`) are checked with `mendari.release_format` against the
  deployment's published key set, pinned on first use; a key it does not know is accepted only
  through introductions from one it pins. Once tokens were seen, a released answer without one is
  refused (`ReleaseDowngraded`); a replay's `not_replayed` token is followed by a fresh ask.
- **`run_action`** requires a fresh release even on an unsigned deployment. It checks
  any release token, takes an online action's start, calls the
  runner's own `effect(effect_key=<action id>)` and sends the receipt. The client calls only that
  callable, in the runner's process: Mendari's server runs no effect (ADR-0023).

- **The engine's log** (ADR-0039, point 6; docs/spec/log.md section 10.3): given the log's trust
  entry (`LogTrust`, configuration only, never the engine's word), `log_head` and `check_export`
  check its heads and its export, and keep, per origin, the last head, the introductions, the
  heads no export covers yet and the evidence of a fork (`LogHeads`,
  `~/.config/mendari/log-heads.json`, its owner's alone); `SplitView` is two histories of one
  log. `decide` keeps an answer's pending receipt and its commitment, never the answer, until
  `log_receipt` checks the full one against it; `check_answer` checks an answer by its receipt.

It imports nothing of Mendari but `mendari.retrying`, `mendari.release_format` and
`mendari.log_format`, which stand alone too (`pyproject.toml`'s import contracts), on httpx and
pyca/cryptography.
"""

from __future__ import annotations

from mendari.client._client import OPERATIONS, Answer, AnswerTooLarge, CallFailed, Client, Ran
from mendari.client._logs import ExportChecked, LogCheckFailed, LogHeads, LogTrust, SplitView
from mendari.client._releases import ReleaseDowngraded, Releases, entry_of
from mendari.release_format import ReleaseRefused, Trusted
from mendari.retrying import DEADLINE_S, new_key

__all__ = [
    "DEADLINE_S",
    "OPERATIONS",
    "Answer",
    "AnswerTooLarge",
    "CallFailed",
    "Client",
    "ExportChecked",
    "LogCheckFailed",
    "LogHeads",
    "LogTrust",
    "Ran",
    "ReleaseDowngraded",
    "ReleaseRefused",
    "Releases",
    "SplitView",
    "Trusted",
    "entry_of",
    "new_key",
]
