# Provider accounting before overlap

ADR-0032, 2026-12-12. Compared `d4c93801` with `d3b28f4a` on Python 3.12.12 using
synthetic inputs and in-process services. No scheduling or admission changes.

The sender reports each call once. `DecisionUsage` groups validated prices by run, member
and slot. A batch keeps its first valid share's position even when unread, or the sender's
if none is valid. Local and canned leaves add only to the decision. An unpriced send
makes its total unknown. Ten USD 0.001 replies in a 5 + 5 check still give 0.01 on the
decision and 0.010000000000000002 on the meter.

## Measurements

Returned and stored decision totals in USD and input/output tokens, from
`tests/test_provider_accounting.py` on SQLite and disposable Postgres 16.16.

| Synthetic case | Before | After |
|---|---:|---:|
| Three LLM draws, one invalid distribution | 0.002 · 20/10 | 0.003 · 30/15 |
| Three invalid distributions | 0 · 0/0 | 0.003 · 30/15 |
| Invalid sender, valid share on a skipped checker | 0 · 0/0 | 0.001 · 10/5 |
| Live answer then canned fallback | 0.25 · 7/3 | 0.375 · 14/6 |

- All valid/invalid patterns for 1–5 primary and 0–5 checker draws, with and without
  prices on invalid replies, gave 7,812 decisions and 61,920 sends. Token or cost
  mismatches fell from 7,752 to zero. Across 17,888 mixed two-slot decisions, 50,394
  sends and 25,824 local or canned outputs also reconciled exactly. Answers, signals,
  outcomes and meters matched the base. The 390 budget/quota cases retained 1,220
  sends with their ordered upstream keys.
- `RUN` and evaluation budgets retain output-based totals pending compatibility review.
  The 600-case demo and synthetic repeats and checks gave identical ledger bytes and
  result hashes at one and eight workers. Prior records, reports and chain hashes stayed
  byte-identical after new writes on both databases in off, hash and encrypt modes.
- JSON and FHIR returned 24 verifiable answer commitments, including shadow decisions.
  Twelve keyed JSON replays made no calls. The default suite passed 16,984 tests with
  73 skips, covering all 226 changed statements and 70 changed branches.

## Settlement and open boundary

`tests/test_provider_settlement.py` interrupts sends, rebuilds and writes. Only known
unrecorded work gets a separate bounded usage write. An uncertain COMMIT or fenced claim
never triggers one. Direct and pooled Postgres retained one statement under the chain
lock for a metered record and none for separate usage. Process death remains uncovered.
Future dispatchers must fold each draw's meter and grouped price once in logical order.

The implementation review identified a mixed live and canned path that had
discarded a failed or conflicting earlier proposal. All twelve read and draft
cases initially released the action. They now hold it, including on a repeated
ask. A cancellation after a paid reply also settles known unrecorded usage,
and a busy signal after a confirmed standalone commit no longer reports the
charge as lost. Across SQLite and Postgres 314 focused tests passed with one
skip. Repeat dispatch remains serial.

**Lost guard count at review.** On both revisions, take over an expired claim, let the stale
claimant write and cut the Postgres reply after COMMIT (`test_record_write.cut`).
The transaction lookup confirms usage once. With `counts=None`, driver recovery can
return an answer despite zero decision rows. Proving the guarded effect needs separate
ADR-0037 review. Never infer it from usage or replay the call.

The combined E4 branch now requires both the committed reservation and the
original creation event on this recovery path. The direct and pooled Postgres
regressions in `tests/test_guarded_recovery.py` first returned the stale answer
with no decision. They now refuse it, preserve the new claimant, and count the
actual usage once. The busy and missing witness tests withhold the answer
without submitting a second usage write.
