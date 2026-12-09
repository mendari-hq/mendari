# Engineering completion, resumed 2026-12-08

Owner authorization: complete the engineering program and its pending enhancements;
use independent design and implementation reviewers. All delegated work uses
Opus 5.5, medium effort, Ultracode enabled, as requested. Runtime implementation
follows reviewed designs. Research preview and synthetic-data boundaries remain.

## Baseline and evidence

Baseline `a26be3cb` matched remote main at inspection. E0/E1 and E2 instrumentation
are merged; ADR-0033 stage 1 is merged. The engineering standard still has 12
statements with unfinished acceptance criteria. The lock ratchet records 101 sites,
98 above one statement; these are baselines, not proof that E3 is complete.

No test or deployment result is inferred from an audit. Historical task checkboxes
are subordinate to code and current verification. Each increment records its exact
commit, checks, independent findings, disposition and deployment evidence.

## Ordered work

- [ ] E3 counter isolation: ADR-0036, independent design review, explicit unchained
  writing sessions and a bounded pool distinct from readers and chain writers;
  contention tests on direct Postgres and PgBouncer, SQLite semantics preserved.
  Implemented on `eng/program-completion` (uncommitted, 2026-12-08), ADR-0036 Accepted
  with the design review's corrections (a)-(c): `session(counter=True)` and `atomic()`
  take a `counters` pool on Postgres (`MENDARI_DB_COUNTERS`, 2; connection wait the
  lock's bound at most, `Bounds.counter_connect_s`); budgets, quotas, principal caps,
  `add_usage`, rate buckets and registry token use moved; sign-in sessions, tokens,
  sign-in's and a token's rate buckets (`SIGN_IN_CLASSES`, after the implementation
  review), user records, job bookkeeping and checkpoints stay on readers (ADR-0036, "What
  building it found"). Evidence: `tests/test_counter_isolation.py` (read, readiness,
  `hold_automation`, the signed-in `POST /api/holds`, and a sign-in with no session
  then a hold, rate limits on, complete while every counter waits; each moved caller
  seen on the counters' pool by its own call; direct and PgBouncer, synchronized on `pg_blocking_pids`; caps under twelve
  callers; atomic two-limit commit/rollback; read-only, not-migrated and fenced stores;
  bounds, `within`, short connection wait, pool close), the reworked limitation test
  in `tests/test_bounds.py`, and `tests/test_round_trips.py` on direct and pooled
  Postgres with `tests/baselines/round_trips.json` unchanged. Open: independent
  implementation review, browser suite, commit and merge. A decision waiting on a
  held usage-ledger row under the chain lock remains, with the next item.
- [ ] E3 other exclusive sessions: classify every ratcheted site, reduce round
  trips, bound and justify any exemptions, keep uploaded bytes outside the lock,
  and preserve the one chain order. Account separately for a decision waiting on
  a usage-ledger row while holding the chain lock.
- [ ] E3 load evidence: hosted-pooler trial, twice-capacity mixed load, tenant
  interference, wait bounds, and preparation for E4 predicates and E7 RLS.
- [ ] E4: reviewed retry contract and permanent failure scenario; close all four
  simulator hold windows and recheck repeated action authorization; idempotency
  across mutating APIs; signed releases, effect receipts and Python client.
- [ ] E5: log specification and vectors before implementation, Merkle inclusion
  and consistency proofs, privacy/erasure analysis, externally retained heads,
  separate TypeScript verifier and registry-client verification.
- [ ] E6: persisted replay inputs and release corpora, versioned contract checks,
  upgrade/rollback drills, independently retained recovery journal, continuous
  archiving and measured recovery time/data loss.
- [ ] E7: forced database tenancy under a non-owner role, invalid-row constraints,
  per-organization managed keys including the on-premises story, complete text
  inventory and erasure tests, 1M/10M-event measurements and soak.
- [ ] Provider enhancements: ADR-0032, concurrent repeat/check with distinct stable
  draw identities, upstream circuit breakers excluded from evaluation jobs,
  measured upstream behavior and automation impact.
- [ ] Apply ADR-0035 to new or changed signed formats. Group commit remains
  conditional on ADR-0033's measured trigger; trust-core T1b-T5 remain separate.

## Cross-wave constraints identified by the independent audit

An in-lock hold check must keep the returned result, persisted outcome, review
status, action dispositions, held texts and digest consistent. Updating just the
database outcome is not sufficient. A repeated action query must not extend a
release past a covering hold merely by returning an old disposition.

Idempotency identity includes organization, caller and operation, and upstream
identity distinguishes each intentional repeat draw. A local reservation cannot
promise exactly one upstream execution after a crash without an upstream dedup
contract. Lease expiry must not allow a stale owner to commit. Replay respects
the actual PHI mode and erasure rules; it never reconstructs discarded text by
calling the model again and calling that a replay.

E4 effect receipts and E5 decision-inclusion receipts are different objects.
Any new table, event kind or payload key follows ADR-0028's migration and writer
pin rules. New signed formats account for ADR-0035 from their first version.

## Current execution

The initial independent audit is complete (read-only, no tests run). ADR-0036's
independent design review is underway. The remaining E3 implementation plan and
E4's proposed design are being authored in isolated checkouts. No runtime change
has been made or engineering wave newly declared complete.
