# Engineering program status

Updated 2026-12-16 UTC. The [engineering standard](../../docs/engineering-standard.md)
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

- 0.5.1 (`v0.5.1` on `f5a3b8fc`, release run 49236445154, its `verify-release` job included)
  is on PyPI since 2026-12-14. It ships E6's compatible reader, layout recognition and the
  activation controller. It ships only a two-test trial of the fixture hook, so its own suite
  cannot run on the expanded layout: the whole-suite hook needs a later release before any `/6`
  writer (ADR-0040, "Proof and rollback"). What the hosted service runs was not checked
  for this entry. The section below describes the work as it stood before that release.
- [0.5.2](https://github.com/mendari-hq/mendari/actions/runs/49776946310)
  shipped from `v0.5.2` on `78deca90`. All 13 public checks passed in the
  release job on AMD64 and independently on ARM64. Both distributions matched
  the rehearsal and the local builds of the tagged commit. The signed engine
  and source indexes each named that tag, commit and publication run.
- The only release installed by the compatibility tests is 0.6.0, since
  2026-12-19 ([Batch 8](e6-engine-6.md#batch-8-close-requirement-7)). The next
  published release replaces it under ADR-0028. Until either writer mark
  rises again, the fence is tested with stores created by hand. Earlier runs remain
  historical observations.

## 0.5.2 qualification

The 0.5.2 release keeps the research preview status and the two existing
writer marks. No upgrade activates the queue indexes or enables a new writer.
The [strict 0.5.1 runs](e6-previous-suite.md#version-051) used the original tag
without adding a hook. Version 0.5.2 ships its own
[whole-suite hook](e6-fixture-observer.md#the-whole-suite-hook).
The [signed upgrade and rollback](e4-site-cutover.md#published-052-images)
passed, including recovery after six interruptions. After the baseline
switch, the new tag and two fresh observations of its PyPI wheel agreed on
all four contract surfaces. No version transition exception remains.
The 0.5.2 compatibility suite passed 70 cases and skipped ten cases for
different writer marks. Six replay runs across three Python versions and
two hash seeds reproduced the expected results on 1,222 projections each.

Checks at `69f226b9` on 2026-12-16 UTC used disposable stores and synthetic cases.

- The source distribution and wheel reproduced byte for byte in another build
  environment. A fresh pip installation completed the first-use walkthrough in
  57 seconds, including creating and testing an agent and serving the console.
  The 600 demo outcomes matched the published wheel individually. Both automated
  326 cases, nine incorrectly.
- The [contract comparison](../../tests/contracts/README.md) matched the 0.5.1
  tag and two observations of its published wheel. Only the registry's version
  row digest and the public reference to it changed when the version in its
  metadata changed. In the replay suite, 1,222 projections on each of Python
  3.11, 3.12 and 3.13, seeds 0 and 2, gave no historical mismatches or policy
  changes. Each run reproduced the two expected arithmetic differences.
- The latest-release suite passed 70 tests on SQLite, PostgreSQL and PgBouncer.
  Ten cross-mark cases skipped because the two versions write identical marks.
  The [local site rehearsal](e4-site-cutover.md#local-052-candidate) passed in
  both directions and after six interruptions.

On 16 December 2026, [Wave 7](https://github.com/mendari-hq/mendari/pull/503)
passed all 59 checks. The [six database runs](e6-fixture-observer.md#candidate-results-for-052)
matched across the three layouts on each backend. The annotated tag
`v0.5.2` points at merge `78deca90` with the tested tree.
The [release rehearsal](https://github.com/mendari-hq/mendari/actions/runs/49760580482)
built the package, checked the two image architectures and assembled the
corresponding source. Publishing was disabled. The wheel and source archive
matched independent local builds of the tag byte for byte. The clean
first-use check took 15 seconds on the runner and 22 seconds locally.

### Public registry observations

On 2026-12-16 UTC, a clean installation of the locally rebuilt 0.5.2 wheel
fetched `mendari/portal-message-agent@0.3.0` three times using public reads
and fresh in-memory pins. Each pull verified the shipped trust entry, publisher
and registry acceptance. The TypeScript follower separately checked the three
signed registry notes against the public trust entry from the 0.5.1 tag.

| Signed at (UTC) | Tree size | SHA-256 of signed note |
| --- | ---: | --- |
| 00:00:27.694 | 2 | `d75678dc158729b9be2d6bf0ce14d50d7e90e5ed4a099e514dd3a56cb49435a7` |
| 00:30:27.279 | 2 | `b295c4e4d826296d7285262c93f6d9f32e459790c9237138d9919d4c99bdc2d1` |
| 01:00:26.291 | 2 | `cf11c17d35ced891e234dd4754c8539408114b0780d4666469710e0a53376188` |

The root, withdrawal commitment and archive stayed identical. At 00:59 UTC the
hosted engine and registry reported 0.5.1 and the database was ready. These
observations establish current public verification and renewed signatures on the
same registry tree. The [cutover check](../../docs/operations/upgrades.md#check-the-signed-registry-from-a-separate-machine)
also needs an independently saved pre-migration acceptance and final checkpoint,
plus an authenticated scheduler receipt. The engine log and retention of external
exports require separate evidence.

## Earlier local integration

At this stage the production baseline was 0.5.0. The compatible reader keeps
engine `/5` and accepts registry `/4`. New stores and ordinary upgrades
use layout zero. A separately prepared engine may also have the two
exact [queue indexes](e6-layout-bridge.md#queue-layout-recognition).
There is no automatic expansion, activation or hosted migration here.

[#478](https://github.com/mendari-hq/mendari/pull/478) merged into
`eng/e5-phase4` (`6a622133`) with all 38 CI checks green, advancing
[the registry draft](https://github.com/mendari-hq/mendari/pull/477). Keep previews
independent of the production database and signing identity. This remains
a research preview. Five of the fifteen engineering statements have no
remaining item in the standard. Statements 2, 4–11 and 14 remain open.

| Work | What has been exercised locally | Evidence still needed |
|---|---|---|
| E3 | Bounded Postgres reader pipelines reduced signed-in decision trips from 19 to 13 and fresh keyed trips from 26 to 18. Pre-auth overload shedding now answers directly on the event loop without spawning a request task, and `_pipelined` reuses one cursor for utility statements. The [pressure trial](e3-trials/pressure.md#measured-outcomes-on-december-13) still missed the 1.20× limit on both database paths; `tests/test_e3_recent.py` adds a test-only recent-peer admission control. | Matched service trials at useful throughput, including the single-worker shape. Keep the 1.20× limit. |
| E4 | [Application checks](e4-effect-matrix.md) exercised both sides of the business commit for 68 keyed operations on SQLite, Postgres and PgBouncer. The [callback run](e4-trials/callbacks.json) reconciled 886 online starts with calls and durable receipts across 12,013 requests, 1,175 dropped requests or answers and five simulated crashes. No duplicate decisions or repeated effects were observed. The [transport checks](e4-transport-matrix.md) cover 59 JSON methods, nine empty responses and the 37 exceptions to keyed replay. The [site cutover gate](e4-site-cutover.md) pins stopped backups across the 0.5.0→0.5.1 retry protocol change and refuses newer dump bytes under a legacy reader. The five [0.5.0 retry trials](e4-predecessor.md) give the same results on SQLite, Postgres and PgBouncer, and a decision whose `COMMIT` lost its answer is kept once. | The direct and pooled tests passed all 408 transaction interruption cases each. Real worker exits passed on three database paths. Drain older writers and reconcile outstanding uploads and unanswered requests before cutover. |
| E5 | [Signed registry](e5-log.md) migration, withdrawals, first-pull checks and [archive recovery](e5-hosted-archive.md) on synthetic data. Both verifiers accepted an offline million-event archive. The [release test](../../tests/test_registry_upgrade_check.py) matched the prior acceptance and authenticated idle turn on SQLite and Postgres. | Migration continuity, authenticated scheduler receipts, the deployed engine head, external retention, access isolation and the measured gap to external coverage. |
| E6 | The [bridge](e6-layout-bridge.md) matched the tagged source and wheel observations with the declared field changes. [Offline replay](e6-replay-trial.md) matched 144 detached historical judgments. All 24 stored `/5` cases stayed legacy. [Private SQLite fixtures](e6-fixture-observer.md#prepared-sqlite-trial) and the [activation controller](e6-activation-authority.md) remain isolated tests. | The [stricter predecessor collector](e6-previous-suite.md#version-051) passed on 0.5.1's own stores. A released bridge, complete expanded-layout coverage and independent deployment fencing must precede any `/6` write. |
| E7 | [72 observations](e7-data-lifetime.md) directly examine 348 of 592 fields, every one that holds or could hold text among them. The [survey](e7-rotation-survey.md), [head](e7-head-trial.md), [row](e7-row-trial.md), [Postgres scope](e7-scope-trial.md) and [SQLite scope trials](e7-sqlite-scope-trial.md) use synthetic data. [Six 100,000-event builds](e7-trials/engineering-100k.md) agreed on the same logical fixture. The [soak schedule, scorer and paced driver](e7-trials/soak.md) (two five-minute runs in real time, one failed on a busy machine and one passed), [mounted engine+registry fixture](e7-trials/mounted.md) and [mixed ASGI control](e7-trials/mixed.md) are in place for a dedicated runner. | Database-enforced ownership, valid row domains, managed keys, cleanup of retained copies, large-scale (1M/10M) and sustained (24h soak) operation on a dedicated runner. A blocked read can still leave a sealed copy. |
| Providers | [Accounting](provider-accounting.md) and [paired repeats](provider-concurrency-and-availability.md#repeat-only-rest-trial) used simulated calls. With three primary and three checker draws at 20 ms of delay each, increasing the width to two raised p95 from 216.91 to 288.33 ms. Serving remains serial by default with the opt-in circuit off. | Sustained measurement and independent approval before a live trial. Speculative checks and circuit breaking remain disabled. |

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
  covered the 12 cached published versions through 0.5.0. The integrated
  browser run at `4555347f` passed all 581 checks.
  The earlier evidence applies to its recorded revision.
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

## Integrated verification on 2026-12-13 UTC

The original Python 3.12 run at `32054a08` used six workers, SQLite,
isolated Postgres 16.16 and PgBouncer. **23,375 passed, 94 skipped and
five failed** out of 23,474 collected cases. The lock check observed 99
exclusive sites. Reopening the log reached 11 statements. The ordinary
guarded business commits retained their one-statement boundary.

All five failures passed in a focused run at `41321608`. It included
the test files assigned to the worker whose paths showed gaps in the
coverage report, the affected checks and new controls. **5,079 passed,
22 skipped and zero failed**. The runs overlap. The entire suite ran
once, followed by the focused check. Each failed node ID was matched
to its passing result.

- The deployment inventory now checks the serial repeat default in
  the operations guide, Compose, the on-premises example and Kubernetes.
- Two inventory checks now recognize the offline circuit table's local
  salt. The job check follows a measured slice through its caller to
  the publisher that handles a cut.
- A pooled rollback check compared rows returned in different orders.
  Restoring identical rows in reverse insertion order reproduced it on
  SQLite. The test now reads every table by its primary key. Its new
  control also checks that a real append changes the snapshot. Both
  cases passed on SQLite, direct Postgres and PgBouncer.

The combined report measured **97.29% of statements** (63,134 of 64,894)
and **93.95% of branches** (19,896 of 21,178). Changed-code coverage was
96.62% against `5a76ab65` and 96.80% against `079ed81f`. Between the
two measurements only API help and retry explanations changed in the
package. The coverage tool raised 20 floors at `3ecebb9a`. Both base
comparisons passed and all 229 coverage-rule tests passed.

The fresh mutation run at `32054a08` passed **6,244 of 6,244** counted
mutants. The checker confirmed the 17 existing equivalences separately.
The six measured modules are unchanged in the final candidate.

The three follow-up reviews completed against `ed7b30d4`. The receipt
checks now require durable events. The replay trial checks the original
row digest and the named synthetic input. The queue and retention review
confirmed the tested semantics and found remaining work on organization
indexing, reader attribution and diagnostic reproducibility.
None of these runs proves hosted behavior or constitutes release approval.

### Follow-up evidence for the compatible reader

The [release check](../../scripts/check_registry_upgrade.py) now needs the
original acceptance, final signed checkpoint, an independent listed pull
and a later idle signature tied to the authenticated scheduler response.
Retain every intermediate observation across growth. A larger consistent
tree must preserve every previously observed withdrawal. Capture the
acceptance before migration. Its timestamp alone cannot prove the order
of observations on the same UTC day.

Real 0.5.0 inserts and a deliberately incompatible required column were
checked on both database engines. The [two-URL startup measurement](e6-layout-bridge.md#complete-startup-over-separate-urls)
recorded the serving snapshot separately. Each new queue index adds
one catalog row on open. A long Postgres agent ID still receives a full
equality check after an indexed prefix lookup. [Kubernetes upgrades](../../deploy/kubernetes/migrate.yaml)
must drain earlier Jobs and check both stores after interrupted migration.

At `a2163f75` the wheel and source archive each installed in a fresh
environment and ran the eleven synthetic triage checks. The two builds
matched byte for byte. An independent comparison of the installed 0.5.0
wheel and both candidate packages found the same 600 outcomes,
recommendations, priorities, reasons, answers and usage. All three runs
automated 326 synthetic cases, including nine wrong automations. The
[regression](../../tests/test_demo_release.py) also compares the other
stable decision fields. A later build still needs its own artifact checks.

CI run 49153327278 exposed a test-only cost increase from setting up
a rollback inside a business transaction. [Moving that setup](e4-effect-matrix.md#losing-the-database-reply)
kept the one-statement limit. The independent lock check passed on the
revised sample. Two of three coverage jobs reached the 30-minute limit at
95% and 94%. The new six-part split assigns every file to one half of its
previous partition. The saved 23,856 selected nodes partitioned into
3,034, 3,337, 5,078, 4,014, 3,654 and 4,739. The test population, per-job
timeout, coverage floors and lock checks remain in force.

## Remaining acceptance work

- [ ] E5 phases 4 and 5. Verify migration from earlier registry versions, signed
  publication and withdrawal history, trust on every pull, private namespace
  access, scheduled heartbeats, both verifiers and the streaming memory bound.
  On 2026-12-12 the hosted registry's acceptance key matched the one in the
  client. Its separate log key and origin were set in Vercel Production only.
  The built 0.5.1 wheel reproduced the [public trust entry](../../docs/operations/registry.md#checking-a-version-against-the-signed-log).
  Production still served 0.5.0 at that check. The [public observations](#public-registry-observations)
  now cover signed heads, fresh pulls and two idle renewals. Continuity across
  migration and proof of the scheduler's actions remain open. Keep the credential
  and log origin out of preview deployments.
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
