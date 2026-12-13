# Engineering program status

Updated 2026-12-13 UTC. The [engineering standard](../../docs/engineering-standard.md)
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

The local branch is `eng/program-integration`. The build from `e8107052`
includes the implementation and deployment guidance. The separate draft
for the registry does not include the later integrated work. This remains
a research preview. Five of the fifteen engineering statements have no
remaining item in the standard. Statements 2, 4–11 and 14 remain open.

| Work | What has been exercised locally | Evidence still needed |
|---|---|---|
| E3 | All 30 earlier trials missed isolation. The [first two-worker pair](e3-trials/routing-experiment.md#first-direct-pair) also missed the 1.20× limit. Transport errors and different useful rates prevented attribution. | Matched service trials at useful throughput, including the single-worker shape. Keep the 1.20× limit. |
| E4 | [Application checks](e4-effect-matrix.md) exercised both sides of the business commit for 68 keyed operations on SQLite, Postgres and PgBouncer. Across two instances, 12,008 requests included 1,175 dropped requests or answers and five simulated crashes. No duplicate decisions or repeated effects were observed. The [transport checks](e4-transport-matrix.md) cover 59 JSON methods, nine empty responses and the 37 exceptions to keyed replay. | Uncertain transport outcomes across the inventory, real worker loss and mixed-writer rollout. Drain older writers and reconcile outstanding uploads and unanswered requests before cutover. |
| E5 | [Signed registry](e5-log.md) migration, withdrawals, first-pull checks and [archive recovery](e5-hosted-archive.md) on synthetic data. Both verifiers accepted an offline million-event archive. | Independent deployed trust, scheduled heartbeat, external retention, access isolation and the measured gap to external coverage. |
| E6 | The [bridge](e6-layout-bridge.md) matched the tagged source and wheel observations with the declared field changes. [Offline replay](e6-replay-trial.md) matched 144 detached historical judgments. All 24 stored `/5` cases stayed legacy. [Private SQLite fixtures](e6-fixture-observer.md#prepared-sqlite-trial) and the [activation controller](e6-activation-authority.md) remain isolated tests. | The [stricter predecessor collector](e6-previous-suite.md#ordinary-predecessor-observations) still needs two clean runs. A released bridge, complete expanded-layout coverage and independent deployment fencing must precede any `/6` write. |
| E7 | [26 observations](e7-data-lifetime.md) directly examine 79 of 592 fields. The [survey](e7-rotation-survey.md), [head](e7-head-trial.md) and [row trials](e7-row-trial.md) use synthetic data. [Six 100,000-event builds](e7-trials/engineering-100k.md) agreed on the same logical fixture. | Database-enforced ownership, valid row domains, managed keys, cleanup of retained copies, large-scale and sustained operation. A blocked read can still leave a sealed copy. |
| Providers | [Accounting](provider-accounting.md) and [paired repeats](provider-concurrency-and-availability.md#repeat-only-rest-trial) used simulated calls. With three primary and three checker draws at 20 ms of delay each, increasing the width to two raised p95 from 216.91 to 288.33 ms. Serving remains serial by default. | Sustained measurement and independent approval before a live trial. Speculative checks and circuit breaking remain disabled. |

## Local build checks

- A source archive and wheel each contained the expected 379 files.
  Rebuilding from `e8107052` with different paths, source timestamps,
  locale, time zone and file permissions produced identical bytes.
  These packages have no release signature or publication provenance.
- The wheel's own verifier reproduced the documented
  [registry trust entry](../../docs/operations/registry.md#checking-a-version-against-the-signed-log).
  The pinned log origin is `openhealth-hub-gray.vercel.app/mendari/registry-log`.
  The existing acceptance identity is unchanged.
- [The contract check](../../tests/contracts/README.md) matched the tag,
  two wheel observations, two selected SQLite tests and an incompatible
  control. Eight changes to descriptions of retry exceptions are bound
  to their exact values. No released observation was rewritten.
- Earlier integration checks passed 581 browser tests at `bb8831fd`
  and 123 older-release tests at `acc95e88` with one skip. The latter
  covered the 12 cached published versions through 0.5.0. These are
  results at those revisions. No dashboard files changed after that
  browser run.
- The [separate million-event check](e7-trials/queue-recovery.md) verified
  the expected queue results, 1,000 input reads and 396,130 notes. A
  request for an empty organization took 20.75 seconds on the loaded host.
  A [disposable SQL comparison](e7-trials/queue-recovery.md#private-index-comparison)
  matched all 12 pages. Adding an agent filter to the second index kept
  a missing-agent lookup fast. The full trial remains incomplete.
- Strict documentation, exclusions and notices passed for 78 pages.
  Ruff and all nine import contracts passed. Mypy checked 949 files.

| Local validation artifact | SHA-256 at `e8107052` |
|---|---|
| `mendari-0.5.1.tar.gz` | `170dbfadf2a2b93a6833c7ea3bb170f69128f2d363edc176cb4eccc933e62519` |
| `mendari-0.5.1-py3-none-any.whl` | `5132187859304b0f0dfd781a507cca18e7eb15120a55262326913b00dfe914d9` |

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
  workload shapes and verify uncertain commits, restarts and mixed writers.
  The build dependency pins and reproducibility check merged in #476 (`079ed81f`).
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
