# Engineering program status

Updated 2026-12-12. The [engineering standard](../../docs/engineering-standard.md)
lists the acceptance checks. A release proves only the work its checks cover.

## Released

- E0, E1 and E2 instrumentation are on main. Production provider concurrency and
  circuit breakers remain separate under the proposed ADR-0032.
- 0.4.0 (#444, `1edf103e`) brought the counter pool, the first E3 write batches,
  the four hold-race fixes, retry support for the first keyed routes, signed
  action releases, effect receipts and the Python client. The E4 pooler trial
  and the first three hosted nightly order checks are recorded in [the retry plan](e4-retry-contract.md).
- 0.4.1 and 0.4.2 completed the planned E3 batches. The chain-lock statement
  limit is one. [The load results](e3-completion.md) still show cross-tenant
  latency, and the SQL hashing and group-commit changes keep their measured trigger.
- 0.5.0 (#475, `99732607`) shipped [E5 phases 0 through 3](e5-log.md), including
  the independent TypeScript verifier. The release workflow (48918904943) and
  the documentation deployment (48932141517) succeeded. The production engine,
  readiness and public registry all reported 0.5.0. The registry's published
  acceptance key matches the shipped key. The engine log needs sign-in, so its
  first signed head has not yet been independently checked here.

## Local integration

Production remains on 0.5.0. The candidate keeps engine `/5`, registry
`/4` and layout zero. No hosted migration, archive account, new managed
service or change of serving defaults is part of the local work. A production
maintenance window and release require a separate decision.

| Work | What has been exercised locally | Evidence still needed |
|---|---|---|
| E3 | All 30 prior organization trials missed isolation. The [routing experiment](e3-trials/routing-experiment.md) checks planned offers, all sparse statuses, observed worker placement and unrounded waits. | Matched service trials at useful throughput, including the single-worker shape. Keep the 1.20× limit. |
| E4 | [The integrated routes](e4-replay-completion.md) cover 68 keyed operations, 15 natural operations and 22 exclusions. The client inventory agrees. A job claim protects possible paid work from the outset, including on an unkeyed call. | The full integrated retry matrix, compatibility and measured lock checks. Drain older writers and reconcile outstanding uploads and unanswered requests before cutover. |
| E5 | [Signed registry](e5-log.md) migration, withdrawals, first-pull checks and [archive recovery](e5-hosted-archive.md) on synthetic data. Both verifiers accepted an offline million-event archive. | Independent deployed trust, scheduled heartbeat, external retention, access isolation and the measured gap to external coverage. |
| E6 | [Reader and catalog bridge](e6-layout-bridge.md), [ordinary predecessor fixtures](e6-previous-suite.md), [explicit child observation](e6-fixture-observer.md) and [offline activation controller](e6-activation-authority.md). | A released bridge, predecessor-owned coverage on the expanded layout and independently enforced deployment fencing. The first incompatible write stays disabled. |
| E7 | [Column and content inventory](e7-data-lifetime.md), source checks, [read-only survey](e7-rotation-survey.md), [disposable chain-head](e7-head-trial.md) and [row trials](e7-row-trial.md) on both databases, and [four matching engine builds](e7-trials/engineering-100k.md). | Database-enforced ownership, valid row domains, managed keys, cleanup of retained copies, large-scale and sustained operation. |
| Provider work | [Accounting](provider-accounting.md) and [paired repeat measurements](provider-concurrency-and-availability.md#repeat-only-rest-trial) used simulated calls. The default is serial. | Sustained measurement, timeout evidence and independent approval before any live trial. No speculative checks or circuit breaking are active. |

## Remaining acceptance work

- [ ] E5 phases 4 and 5. Verify migration from earlier registry versions, signed
  publication and withdrawal history, trust on every pull, private namespace
  access, scheduled heartbeats, both verifiers and the streaming memory bound.
  On 2026-12-12 the hosted registry's acceptance key matched the one in the
  client. Its separate log key and origin were set in Vercel Production only.
  The built 0.5.1 wheel reproduced the [public trust entry](../../docs/operations/registry.md#checking-a-version-against-the-signed-log).
  Production still served 0.5.0 at that check. The first live signed head,
  continuity across migration, an independent pull and an idle heartbeat remain
  release checks. Keep the credential and log origin out of preview deployments.
- [ ] E5 phase 6. The owner chose [AWS S3 Object Lock](e5-hosted-archive.md)
  in a separate account with six-year compliance retention. Neon remains the
  application database. Keep live infrastructure evidence distinct from local tests.
- [ ] E3 and E4 follow-up. Close the tenant latency gap, measure the outstanding
  workload shapes and finish recovery and compatibility checks across the integrated routes. The build
  dependency pins and reproducibility check merged in #476 (`079ed81f`).
- [ ] E6. Persist replay inputs and release corpora, check versioned contracts,
  drill upgrades and rollback, retain the recovery journal off the database and
  measure actual recovery time and data loss.
- [ ] E7. Enforce tenancy in the database under a non-owner role, reject invalid
  rows, manage keys per organization, inventory and erase all retained text,
  and measure the 1M and 10M event shapes and a soak run.
- [ ] Provider enhancements. Compare concurrent repeat and check with the current
  providers, preserve independent draw identities, isolate upstream circuit breakers
  from evaluation jobs, and measure the effect on automation and cost.

The parked methodology work remains separate. New or changed signed formats follow
ADR-0035. None of this changes Mendari's research-preview status.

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
