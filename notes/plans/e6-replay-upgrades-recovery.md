# Wave E6. Replay, upgrades and recovery

Proposed on 2026-12-12 at `9093244f` and revised after independent design review. This is the implementation and acceptance plan
for [ADR-0040](../../docs/decisions/ADR-0040-replay-upgrades-and-recovery.md).
It covers [engineering standard](../../docs/engineering-standard.md) statements 7,
8 and 9. All new commands, files, jobs and figures below are proposed. Nothing is
checked off. Use only synthetic data. No approval to provision or change infrastructure
is implied by this plan.

## Integration and order

The first independent review reproduced unsafe cases for ordinal zero,
natural proposal identity, restore before a proposal and replacement of an input
hash key. It also reproduced a missing tenant check in the existing replay
helper. The implementation order below incorporates the corrections in ADR-0040.
Recheck the design before production changes. Phase 0 gathers evidence only.
Re-read the current
pins, tags, E5 review changes and intervening E4 route conversions at each boundary.
The tag `v0.5.0` and this checkout both write engine `/5`. Only the checkout writes
registry `/4`. Start from the released E5 registry migration and its verified log
semantics before assigning any new writer numbers. Keep hosted evidence separate
from implementation and local trials.

| Phase | Hand-off | Engine / registry | May ship when |
|---|---|---|---|
| 0 | Contract baselines, fixture harness and red scenarios | 5 / 4 | No writer changes. Baselines are reproducible from the predecessor. |
| 1 | Shared policy inputs, offline evaluator, limits and readers | 5 / 4 | Ship the read-only bridge and additive layout reader after phase 0. The previous suite can now exercise a supplied layout. |
| 2 | Replay-producing record, scan, release corpus and upgrade report | 6 / 4 | First pass the activation controller and both-store rollback checks below. Then prove parity, privacy and predecessor compatibility. First release with replay support is named in the changelog. |
| 3 | Recovery tables expanded, dormant, backfill and rollback rehearsal | 6 / 4, layout 1 | Actual phase-2 tests and binaries run against the expansion. No protected work is accepted yet. |
| 4 | Independent journal, protected operations, fences and reconciliation | 7 / 5 at activation | Combine with phase 5 for activation. Test code and adapters can land behind a disabled enrolment path. |
| 5 | Recovery controller, site continuous archive, fresh trust and destructive drills in isolation | 7 / 5 | The site and SQLite profiles have independent evidence. Advertise only the measured profile. |
| 6 | Hosted recovery adapter and measured disposable-project drill | 7 / 5 | E5 hosted verification, Neon history, fencing and routing have been exercised together. |
| 7 | A repeatable release gate and evidence for the standard | unchanged | Each row cites tests that ran and outstanding deployment gaps stay visible. |

These numbers assume no intervening mark changes. Ship the bridge before relying on
its fixtures, the expansion before activating its write semantics and a compatible
reader before any incompatible producer. Keep the restore controller usable on the
preceding supported layouts. There is no production removal scheduled in this wave.
No change depends on group commit, SQL hashing, a new provider algorithm or E7.

### Rules for every phase

- [ ] Put failing acceptance tests first in that phase's branch. Preserve the failure
  evidence. Land the tests with the code that makes them pass. Require the relevant
  jobs on changes and on release. A skip, empty collection, expired artifact or missing
  predecessor cannot count as success.
- [ ] One independent design review before building and two independent implementation
  reviews after combining the work. One review traces correctness, privacy, hostile
  inputs and failures. The other challenges operating cost, deployment, yield and
  rollback. Record findings, fixes and the focused recheck.
- [ ] Keep the demo at 326 of 600 automated and compare **each case** before and after.
  Preserve review and release semantics. No new upstream request on replay or recovery.
  End-to-end drills use deterministic local fixtures and an isolated counting target.
- [ ] Run the full default suite on SQLite and the project's pinned Postgres, plus the
  browser suite, older-release jobs, direct and transaction-pooled checks, coverage,
  mutation, fuzzers, import contracts, vocabulary, public-tree, release and docs checks.
  Use fresh stores or schemas. Verify container ownership. Never reuse an operator's
  database, credentials, agents or buckets.
- [ ] Keep one statement per normal exclusive Postgres write. Bound counts, bytes,
  parameters and elapsed time. Add any offline DDL or log reopening exemption by name,
  with its measured limit. Check `tests/lock_ratchet.py`, `tests/test_lock_tables.py`,
  `tests/test_round_trips.py`, `tests/test_connection_budget.py` and the real load job.
  No journal, archive or key network call under a database lock.
- [ ] Report decisions/s and p50 at 0, 1 and 5 ms, p95 and p99, direct and pooled,
  DB round trips and statements under the chain lock, hold latency during faults,
  connection maxima, bytes and CPU per decision, host load, CI minutes and reruns.
  Compare the same revision with protection disabled and enabled on identical hardware.
  Preserve the current load and benchmark gates. Investigate a regression before
  considering any explicit baseline change.

## Phase 0. Make the predecessor and the promises testable

### Minimal first slice

- [ ] Pin the actual predecessor and both store marks. Capture reproducible
  synthetic decisions, event inventories, agent messages and HTTP operations.
  Prove a deliberately incompatible fixture fails. Keep historical shapes
  without an authoritative schema explicitly classified as observations.
- [ ] Demonstrate a catalog census and an inert predecessor layout fixture
  with the tests from the tagged source. A published source distribution
  omits the tests. A candidate harness running today's suite does not count.
- [ ] Retain the review counterexamples as reproducible synthetic fixtures.
  Record which demonstrate historical limitations and which are regression
  gates. No writer mark, policy, runtime reply or stored byte changes in phase 0.
  Classify unknown compatibility changes conservatively.
- [ ] Start with fixed inventories and representative semantic fixtures. The
  complete versioned schemas, compatibility checker and expanded-layout suite
  remain separate gates before claiming statement 8.

### Contract sources and release identity

Build `scripts/contract_snapshot.py` and `scripts/check_contracts.py`, a release
index under `tests/contracts/releases/`, and public versioned schemas under
`docs/spec/contracts/`. Keep the source of truth in the installed distribution where
runtime validators use it. Generate the documentation copies and compare their
digests. The test suite must not ship in the wheel.

- [ ] Resolve the most recent **published stable predecessor** by version order.
  Check its changelog section, tag commit, wheel hash, upload cutoff, source tree,
  dependency lock and signed image digest. Use `tests/support/older.py` for its
  isolated installed wheel and child drivers. Use a full Git checkout with release
  tags for historical tests. A development branch may still report the last
  published version. Never choose that branch's freshly generated files as its
  own compatibility baseline.
- [ ] Verify snapshots and fixture indexes against the tagged tree and the pinned
  artifacts. Where an earlier release shipped no schema, extract its actual wire
  shapes and sample rows in a separate process, annotate the limits of the evidence
  and commit the baseline once. No fabricated retroactive replay. Re-run the
  predecessor generator twice with a clean environment. Hash and compare canonical
  outputs. Separate collection of provenance from the immutable release files so a
  wheel never has to contain its own digest.
- [ ] Exercise `server/api_docs.py` and `server/shared.py` through
  `tests/support/contract_world.py`, plus SMART, direct registry and alternate mounts.
  Inventory every method and path, including hidden write paths and writing GETs
  from `server/idempotency.py`. Keep the four contract worlds and verify no operation
  disappeared. Compare ref-resolved request and response schemas, stream framing,
  status and error shapes, auth and retry headers, defaults and enum meaning.
  Capture locally generated FHIR and CDS responses with protocol-aware validators.
- [ ] Generate the manifest schema from `core/spec.py`, keep
  `scripts/provider_config_schema.py --check` and add explicit wire schemas for
  `providers/agent.py` and `agent_kit.py`, including size and conditional rules a
  generated schema misses. Run predecessor kit with new producer and the reverse.
  Use both versions of `mendari.client` against the other server where promised,
  including retries, headers, partial replies, token-on and token-off, receipt proof,
  a key rotation, a withdrawn version and refusal of trust downgrade.
- [ ] Validate every emitted event and stored record in the writer-pin collector,
  including bulk and guarded writes. Cover both chains, activation and migrations.
  Compare the observed kind sets against the pinned sets and the code's inventories,
  and the union of the workers' observations against every declared variant.
  Include historic fixtures for kinds no longer emitted. Fail a new required field,
  unavailable closed-enum value, wrong type, nullability or binding even with the
  same payload keys. Check that `agent.published` before and after the registry
  bridge cannot be interchanged, even if `writer` is changed.

### First tests

| New test | Failure it must demonstrate |
|---|---|
| `tests/test_contract_history.py` | Absent tag or hash, a candidate snapshot substituted for a released one, changed older byte, missing schema, broken local reference, unrecognized compatibility keyword or stale exemption. |
| `tests/test_api_compatibility.py` | Removed operation, tighter request, broader response, changed auth or scope, a different retry status, missing header, added required field or a nullable response where an older reader requires a value. Include a genuinely compatible optional request addition. |
| `tests/test_agent_compatibility.py` | Slot or service identity confused, order changed, omitted action or output keys made mandatory, label set incomplete, score or probability out of range, malformed argument, starter disagreement, changed independent draw identity. |
| `tests/test_stored_contracts.py` | Same keys but a string in place of a boolean, a changed nested array, an absent required key, an event under the wrong store or subject, a public statement with a private field, tampered source or an unknown record revision. |

Use a conservative schema comparator. For the supported JSON Schema subset, implement
and test acceptance-set inclusion in the appropriate direction. Resolve bounded local
references only. Fail an undecidable change with a pointer to the contract location.
Retain examples that disprove compatibility. Prohibit broad ignores and full payload
diffs in CI logs. For protocol semantics use live synthetic request and response tests
against both versions, including a new client against an older server that lacks the
new capability. Keep the old protocol callable until a separately announced retirement.

### The previous release's own suite

Ship `tests/support/next_layout.py` and `scripts/previous_suite.py` in the bridge
source release. They are test infrastructure. The candidate supplies **only** a
verified empty expanded database template or a validated additive layout manifest
to a read-only test harness. No candidate module may replace the predecessor's
policy, stores, clients, assertions or triggers.

1. Collect and run the predecessor tag's default suite in its own checkout with
   its own dependencies and both databases. Record every node id and result. Verify
   imported version and source path in workers and subprocesses. Separately run
   `-m older`, browser and site suites in their existing environments.
2. Run that same default suite again. For ordinary application tests create a private
   copy of the candidate's actual pre-activation expanded store before first use.
   Use DB fixtures for file-backed SQLite and fresh Postgres schemas. For in-memory
   cases use the bridge's test-only connection fixture to copy the prepared SQLite
   snapshot into that connection before opening it. Propagate the template to child
   processes. The [hook and its coverage limits](e6-fixture-observer.md#the-whole-suite-hook)
   distinguish worker reports from commands that share a prepared database.
   Instrument actual opens and require the expected layout digest,
   predecessor writer mark and intact triggers. Include both stores alone and together.
3. Classify tests that specifically require an absent database, a historical mark,
   a broken catalog or an exact old catalog by node id and reason in the **predecessor**.
   Run them unchanged on those states. Publish the list and counts, plus the no-DB
   cohort. Count every operational store open. Fail an unclassified fresh open, a
   new exception, a test removed, a worker that did not report or a newly skipped
   node. The candidate cannot select which predecessor tests count.
4. Protect against a vacuous pass. Insert a bad expansion in an isolated trial that
   changes a default or prevents a predecessor insert. The real suite must fail.
   Compare the before/after catalogs and chain hashes. Do not use
   `MENDARI_OLDER_STEP=mark` as success evidence. It is a negative control.
5. Keep `tests/test_older_releases.py` and `tests/test_older_registry.py` running
   every pinned predecessor. This tests real distributions and fences alongside
   the full source suite. Add `tests/test_previous_suite.py` for hidden skips,
   imports from the candidate, a mismatched template and forged coverage.

The bridge itself still runs the prior suite unchanged on its identical layout.
Until an expansion has run through this harness, the compatibility claim for that
expansion is open. Never use the old writer on a final, incompatible mark to make a
green compatibility report.

## Phase 1. Prove the offline evaluator before storing anything

Deliver `docs/spec/replay.md` with the exact grammar, limits, reasons table,
arithmetic and failure codes. Add `core/replay.py` for the bounded reader, comparison
and explicit revision registry. Keep the gates in `core/policy.py`. Separate pure
policy and checked-action input views from rendering and side effects in
`core/decision.py`, `core/actions.py`, `core/workflow_runs.py` and `providers/signals.py`.
Add the file subcommand to `cli.py`. Put the pure additions under the existing
mutation and constant checks. Ship reader support for the layout distinction in
`core/db.py` and `core/migration.py` with the bridge. No record or pin changes yet.

### Precision trial that can run before implementation

From the checkout, run the following with the project's locked dependencies.
Each seed starts a new interpreter. This reads the current functions without
loading any agent or service.

```sh
set -eu
for version in 3.11 3.12 3.13
do
  for seed in 0 2
  do
    PYTHONHASHSEED="$seed" uv run --isolated --frozen --python "$version" python - <<'PY'
from dataclasses import replace
import math
import sys
from mendari.core.policy import matches
from mendari.core.spec import Condition
from mendari.providers.base import Answer, ProviderInfo

p = math.nextafter(0.9, 0.0)
a = Answer("q", "a", p, {"a": p, "b": 1-p}, ProviderInfo("s", "v", "rules"),
           value=math.nextafter(2.0, 0.0))
shown = a.to_dict()
rounded = replace(a, confidence=shown["confidence"], value=shown["value"],
                  probabilities=shown["probabilities"])
for condition in (Condition(question="q", labels=["a"], min_confidence=0.9),
                  Condition(question="q", labels=["a"], min_probability=0.9),
                  Condition(question="q", min_score=2.0)):
    assert not matches(condition, a) and matches(condition, rounded)
d = {"a": 0.1, "b": 0.2, "c": 0.3, "d": 0.4}
c = Condition(question="q", labels=["a", "b", "c", "a"],
              min_probability=0.6000000000000001)
b = replace(a, label="d", confidence=0.4, probabilities=d, value=None)
order = tuple(frozenset(c.labels))
mass = sum(d[k] for k in order)
assert matches(c, b) == (mass >= c.min_probability)
print(sys.version.split()[0], order, mass.hex(), matches(c, b))
PY
  done
done
```

The two 3.11 results differ on the development machine. The portable test must use
explicit saved permutations as well. Never depend on finding a particular hash order
by chance. For each runtime compare 10,000 seeded normalized distributions of 2 to
255 terms with the two reductions in the ADR. Include zeros, subnormals, ties, close
sums, signed zero and duplicate condition labels. For the selected profile every
bit must agree. Capture on one interpreter and replay with all the others. Check exact
operand integrity by authenticating original bytes to a retained anchor. Test two
adjacent binary64 operands with identical displays and outcomes. A detached
policy comparison correctly reports that match. A modified authenticated input
fails the integrity check even where its evaluation agrees. No epsilon equality.

### Red tests and acceptance

- [ ] Run ordinal-zero vectors through the pure kernel, including primary,
  recommendation, rule, slot, variant and declared action. A prohibited
  first label stays prohibited. Compare null, false and zero explicitly.
  Reproduce an inverted score interval permitted by the legacy reader.
- [ ] Separate internal and external approval provenance. A synthetic callback
  supplies a well-formed, nonexistent approval id. It cannot create stored
  authority or a permanent free-text field. Compare a real scoped approval.
- [ ] Verify canonical `/2` bytes, including duplicate names, added whitespace
  and changed low bits as negative controls. Preserve published `/1` behaviour.
- [ ] `tests/test_policy_replay.py` makes a decision in memory, discards the agent
  and result, then reads only its replay member in a new process. Patch provider
  construction, schema loads, stores, socket opens, dynamic module resolution driven
  by the record, key readers, clocks, id generation and release signing to fail if
  called. Instrument the actual policy and gate functions to require execution.
  Change only the observer and see a mismatch. Change only a live gate constant or
  threshold in the candidate and see the affected fields. A second interpreter of
  the rules in the replay module fails review.
- [ ] `tests/test_replay_arithmetic.py` covers the trial above, missing answer versus
  zero confidence, absent score and score filled from a distribution, thresholds
  immediately below, equal and above, a per-label override and first-match rule
  ordering. Exercise at least one condition reached only by the candidate.
- [ ] `tests/test_replay_reasons.py` tests the same label in two questions, duplicate
  rule names, missing primary with explicit recommendation, multiple failing variant
  requirements in non-lexical order, overlapping failures and answers, fixed versus
  stored governance, translated sets, duplicate limitations, canned, quota, all
  provider cap kinds, duplicate reason strings and identical short workflow id
  prefixes. Compare ordered structural reasons and live human reasons separately.
  For `refused`, `unreadable` and both together, assert zero `apply_policy` calls.
  Include a provider failure that **does** call policy.
- [ ] `tests/test_replay_actions.py` covers all effects, undeclared and composite
  proposals, invalid arguments, same name with different arguments, exact duplicates
  with a later dispute, disagreement without an extra action stop, unvouched
  read or draft, free text, explicit disallow, no recommendation, no action list
  versus an empty one, all four outcomes and a pending or absent review.
  Test an unrelated earlier decision and a transitive earlier step, another digest,
  live versus shadow, and a second evaluation that drops only the shadow stop.
- [ ] `tests/test_fuzz_replay.py` and `tests/test_replay_limits.py` exercise every
  ceiling at, below and above its bound. Include duplicate members, cycles, huge
  integers, exponent overflow, NaN, binary encodings, truncation, arbitrary strings
  in keys and values, unknown revisions and attempts to specify imports, paths and
  URIs. A stream fixture rejects an unbounded read. Measure peak RSS in isolated
  processes over 1, 100 and 10,000 members. Reject growth proportional to file
  size. A failed member cannot print itself or invalidate an earlier result count.

Run the existing `test_policy.py`, `test_policy_reasons.py`, `test_caps_together.py`,
`test_workflow_runs.py`, `test_gate_constants.py` and the mutation job. Compare live
pre-bridge and bridge decisions field for field on every case, including the exact
rendered text on the synthetic fixtures. The bridge ships with a replay reader for
vectors only. No `/5` record is relabelled replayable.

## Phase 2. Commit the final inputs and gate every release

### Before enabling a producer

- [ ] Ship the compatible activation controller before switching on the new
  writer. Verify fencing and readiness of the registry at its unchanged mark,
  as well as the engine. Keep the independent checks for the authority of
  each later action event distinct from a creation receipt.

- [ ] Move the activation controller, census, dry run, both-store readiness
  and rollback rehearsals of phase 3 ahead of every `/6` producer. Package
  immutable runtime manifests with independent test pins. Missing objects
  at an equal mark fail the census before any repair. Prove no silent DDL.
- [ ] Require drain evidence from both stores and their workers, backup
  verification, explicit activation and a durable generation fence. Interrupt
  between stores and require both to stay unready. Exercise return before
  incompatible writes and refusal after one. The registry bridge and opening
  events must never be replayed by an equal-mark expansion.

### Producer and scanner

- [ ] Exercise scoped decision, action, effect and hold reads with the other
  organization's ids. A forged note reference cannot cross decision ownership.
  Require explicit scope and matching event ownership at scanner entry and resume.
  Cover input erasure, retention purge, note-only erasure, retired keys and a
  legacy immutable plaintext record after a mode change as different cases.


- [ ] In `Decision.decide` pass final basis and checked facts into `made` on both
  paths. Attach an immutable internal value to `DecisionResult`, excluded from
  ordinary rendering and repr. Integrate in `_Decisions._prepared`, update the
  engine mark, migration and pin together, and use the existing guard, one write,
  salt, read-back and event hash. Add the read-only scanner outside the request path.
  Retain `_verify._kept`'s full digest check and make the display projection explicit.
- [ ] `tests/test_replay_capture.py` uses `tests/test_stops_moved.py`'s fail points
  and `tests/test_retry_contract.py`'s two instances. Race a hold, registry approval
  revocation for a rule BLOCK and a `with_decision` release, risk revocation,
  replacement and expiry at the chained time including a clock ahead. Test a stop
  lifted while recording, two rebuilds and the third refusal. Compare replay with
  deciding under the final facts from the start. For commit lost then hold, require
  the first committed record and event hash. For stale key generation require zero
  replay rows. Check ids, governance, shadow result, pending state, proposals,
  `output.held` and both E5 commitments.
- [ ] `tests/test_replay_privacy.py` plants a distinct synthetic marker in every
  available text source, including a valid-looking undeclared name, a declared
  name and identifier, approval, hold, rule, fallback, service version, rationale,
  FHIR id, attestation and note. Inspect the new member, detached export, journal,
  metrics, traces, CLI stdout and stderr, errors and test artifacts. Require exact
  JSON field and type allow-lists, no text hash masquerading as an id and no marker.
  Check protected modes and `store_input: hash`, a prior `off` period, key rotation,
  note-only erasure, input erasure, purge, written-round closure and missing keys.
  Existing plaintext in `off` is never copied out. Historical replay is identical
  after erasure. The HTTP retry still reports `410` for `input.erased`.
- [ ] `tests/test_replay_surfaces.py` checks raw stored bytes against
  `decision.created.record_sha256` and event order against the proposal summary.
  Change a stored byte, drop or swap an action, tamper with the observation and
  rehash without the external key. The appropriate digest, semantic or anchor
  check must fail. A detached file cannot be described as authenticated.
  Exercise audit, FHIR, CDS, review, feedback, workflow and all retry surfaces.
  Test that the original answer commitment still opens with the caller's salt.
- [ ] `tests/test_replay_scan.py` checks scope, explicit all-org mode, resume
  after interruption, a moved end hash, sequence gaps, concurrent inserts beyond
  the cut, the largest supported row and all exit codes. Read-only means no
  `input.read`, migration, setting, ledger row or connection to a model.
- [ ] `scripts/replay_corpus.py --check` and `tests/test_replay_corpus.py` replay
  every released set and verify regenerated candidate bytes. Commit an index of
  case ids, branch and cap coverage, declared revisions and file digests. Include
  the demo's 600 cases and synthetic edge fixtures. In the release job use the
  built wheel, pinned clock and entropy, controlled hash seed and fixed latency
  source. Compare stored bytes within each profile, and semantic equality across
  database backends. Run the candidate with the historical profile and then the
  target profile. The order-sensitive example must report a runtime difference
  from 3.11 seed 0 to 3.12, with no policy change on the recorded arithmetic.
  Keep expected results independent of the candidate generator.
  Mutate one old case, skip a case, change one gate and remove or over-broaden a
  release-note entry. Each control must fail. Historical drift cannot be waived.

Exit when `policy_same == policy_total`, each pre-policy case has its expected
`no_policy` result, no supported record is missing or invalid, no unlisted candidate
change exists and all old sets remain byte-identical. Publish the scan's denominator
and legacy count. Re-run `tests/test_record_bytes.py` and
`tests/test_lock_exemption_bounds.py` on the maximum combined input, text, actions
and replay projection. Budget the new bytes explicitly in `_record_bytes` without
quietly raising unrelated rotation limits. Record the change to the pin, the actual
size percentiles and the unchanged decision route trip counts.

## Phase 3. Rehearse expansion, coexistence and the way back

Change the database layer, migration driver, engine and registry schemas,
`install.py`, `server/readiness.py`, `server/vercel.py`, CLI, site wrapper and
the operations runbooks together. Keep independent layout manifests in
`tests/pins/layouts/` with explicit catalog deltas. Start at inferred layout 0
for a verified current catalog. Add layout 1 with the following dormant tables
for each store, using the `hub_` prefix for the registry.

| Table | Keys and evidence |
|---|---|
| `recovery_state` | Singleton deployment, generation, mode, last verified archive coordinate, interlock state and recovery run. External authority must agree. |
| `recovery_ops` | Unique generation, operation id and part. Intent position and digest, scope tag, witness hash, reconciliation and confirmation status. Index work by state and position. |
| `recovery_denials` | Unique scope, class, subject tag and source operation. Denial type, independent key epoch and any verified expiry. Lookup in the same read as the protected use. |
| `recovery_runs` | Fenced run id and bounded page progress including source generation and verified cut. The independent state machine survives loss of this table. |

The only data these tables carry is the bounded metadata of the protocol. Mark each
organization-owned row for future E7 enforcement and test present scoping explicitly.
Do not put journal access secrets or grants in any of them.

1. `mendari migrate --check --json` reports observed and target layout, writer mark,
   missing objects, required drain, preconditions, rollback mode and readiness **per
   store**. It must be side-effect free. `--expand` installs only compatible additions
   and the new layout marker atomically. Update `_schema_opening`, `_open_schema`,
   `_missing`, `found_version` and `migrate_database` together. Same writer number no
   longer implies no work. The formerly current binary must leave the additions alone.
2. Keep the current eligibility and read paths authoritative until activation.
   Backfill derived indices using immutable ids, bounded checkpoints and transaction
   guards. Exercise updates by an older writer between pages. Rerun the tail and
   compare the complete derived state after draining. No invented historical intent.
   The protected horizon begins with a separately signed enrolment point.
3. `--activate` checks freeze evidence, base backup, both catalogs, predecessor
   report, data parity and external generation, then raises the required marks. A new
   store at the active version and an upgraded store converge. Old chained writes
   must be refused even on a warm connection. Fail closed for a half-migrated pair
   and resume by reading the marks. Run `--contract` only on the test fixture in E6,
   outside the normal schema-opening path.
4. Extend the site upgrade note beyond a local filename. Bind the exact from/to
   image digests, both stores' marks and layouts, backup manifest digest, external
   journal position and point of no return. The deployment controller persists
   each completed step independently. Refuse a wrong image or backup before
   editing `.env` or switching routes. On hosted cutover drain warm instances and
   schedules and retire old credentials, including the pooled path. Neither an
   instant binary rollback across a mark nor a preview pointed at production is a
   migration strategy.

### Acceptance

- [ ] `tests/test_layout_migration.py` covers empty, same, older, unknown future,
  malformed, missing metadata with partial DDL, interrupted, locked and concurrent
  migrations. Include a mounted registry and each store alone. Compare row bytes,
  catalog digests, triggers, historical writer marks, seeded notes, held text and
  action verdicts, signed checkpoints, existing E5 bridges and key introductions.
  The old-pin projection and full new-layout check both pass. A cold open of a
  complete current schema runs zero DDL statements.
- [ ] `tests/test_layout_coexistence.py` runs the previous tag's suite as above.
  Keep a predecessor process writing through expansion, run both against the same
  database and prove mutual readability, including nullable old rows and defaults.
  Then attempt a contract with a required reader still present, a failed backfill,
  a stalled reader and a stale verifier. Each must refuse within the configured
  bounds. Prove one real drop of a disposable column after a successful gate.
- [ ] `tests/test_upgrade_rehearsal.py` and `tests/test_site_e2e.py` drive previous
  and candidate images by digest. Rehearse the matrix below with signed evidence,
  duplicate commands and a process kill before and after every irreversible step.
  Use the same commands and state machine the installer exposes. Run the equivalent
  controller against isolated Postgres branches for the hosted path.

| Transition rehearsed on every release | Required result |
|---|---|
| Same writer, including an expansion | Predecessor writes, candidate writes, predecessor resumes, both sets of work persist. No restore or lost rights. |
| Preflight or migration fails before either store commits | No catalog or data change. Old service can resume after positive validation. |
| Engine commits, registry fails, or cut after migration before image switch | No mixed readiness, schedules or implicit rollback. Read state and finish the second store exactly once. |
| Raised mark, no new work | Old warm and cold writers refuse. Restore the bound quiescent copy on a separate target with the compatible image. Check log origins, holds and history. |
| Raised mark, work since backup | Ordinary rollback refuses before mutation. Run the protected restore if the target can honour all restrictions. Otherwise demonstrate refusal and a compatible forward repair preserving the new state. |
| Future contract | Prove the old release has no dependency on the expendable field, perform the removal offline, restart and redo verification and rollback. Keep that path disabled without proof. |

Exit with a per-release report recording the exact previous suite counts by cohort,
old writes accepted by mark, rollback image and target, outage duration, remaining
unresolved work and result of each invariant. Require zero fenced transactions kept.
The `/6` to `/7` rollback proof becomes complete only with the recovery drill.

## Phase 4. Independent journal and recovery enforcement

Build the journal spec and synthetic vectors first. Add a separate, bounded
`mendari.recovery` reader and controller, independent append service with a private
filesystem receiver and S3 adapter, and narrow storage interfaces in the engine and
registry. Keep the verifier free of application imports, credential discovery and
network. Follow the source, effects, dependency, secret and license inventories. The
service's signer is outside the application's trust domain. Co-located storage is
permitted only as an explicitly labelled test double.

### Inventory and writes

- [ ] Generate the coverage inventory from `core/audit/_schema.py`, `hub/registry.py`,
  writer pins, `server/idempotency.py`, CLI and store mutators, the unchained table
  inventory and `docs/security/effects.md`. Require one of a protected intent,
  blanket invalidation on restore, derived state rebuilt from a verified source,
  or a tested reason for exclusion. Fail on new unclassified routes, kinds and
  table writes. Include every `pending` E4 route and direct store calls.
- [ ] Keep the irreversible types in `core/policy.py`. Integrate prepare and confirm
  around the transaction and operation witnesses **inside** `Session.commit_with`'s
  list and claim guard. Enforce the generation at both the store and the route.
  Use the same opening read for recovery denials and scope. For a multi-target
  erase or retention job prepare a bounded set read outside the lock, recheck
  membership under the lock and retry if changed. Split any part exceeding the
  8 KiB journal cap. Never acknowledge a whole batch after only one page.
- [ ] Preserve actual chain order and the one-writer rule. A keyed decision's
  reservation, takeover, response, and release must be bound to the operation
  independently of the input hash epoch. Keep distinct tags for two principals,
  organizations or intentional draws. Confirm the actual witness on lost replies.
  A stale generation cannot finalize, release, abort or cancel a newer request.
  New confirmations use bounded worker batches and retain unconfirmed intents.
- [ ] Place recovery checks at ingress and within the store, before ordinary
  authorization or idempotent response replay can return a capability. Include
  `server/guard.py`, `idempotency.py`, `action_routes.py`, `decide_routes.py`,
  review and FHIR paths, registry and scheduled paths, `core/audit/_replay.py`,
  `_review.py` and `client/_client.py`. A pending or historical response never
  calls a runner's function. Keep E4's normal lost-response retry working in a
  healthy generation. Negotiate the new protocol before enrolling a runner.
- [ ] Pin the generation at deployment start, renew its authority with bounded
  leases, and require the configured store and external authority to agree on
  enrolment. Stale processes lose database, journal, signing and target access.
  Do not let the site wrapper, a standalone registry or `MENDARI_MIGRATE=on`
  accidentally start an older host after restoring a backup.

### Machine checks

- [ ] Fail the keeper after provider execution but before action binding.
  Record paid work once. Check every access path under a provisional id and
  require no release. A lost identity-key epoch quarantines the whole decision.
- [ ] Exercise the lease from closed to serving, delegation, renewal, expiry,
  takeover, exclusive recovery and handback. Consume a permit twice under
  different worker identities. Only one operation may be accepted. Refreshing a
  permit or generation cannot create a second logical effect.
- [ ] Refuse terminal settlement on a preparation without a committed start.
  Restore a committed start without its later terminal receipt. Test both
  ordinary E4 receipts and recovery settlement against that independent result.
- [ ] Bound snapshot size, retained epochs, denials and suffix work independently.
  Measure the snapshot and suffix in timed recovery. Compare the independent
  full-generation fold as a separate evidence step.

- [ ] Run `Client.run_action` from three restored cuts, before the decision,
  before a request-time proposal, and after a finished start. Retry after
  release of the interlock with new request keys, a different authorized
  runner and a rotated input hash key. Keep the natural proposal tag across
  all recoveries and require zero duplicate starts or target effects. Missing
  tag epochs quarantine their affected identities.
- [ ] Settle without an original decision or start using only an authenticated
  journal witness. Try a revoked runner, a delayed terminal report, a duplicate,
  contradictory reports and a second restore. A spent result stays spent.
- [ ] Pause the old controller immediately before each append, seal, recovery
  write, origin reservation, signer access, routing change and target operation.
  Take over in the same generation. Resume the paused controller and assert
  each receiver refuses its stale fencing token. Partition a worker from the
  keeper while a stop fails to prepare. No local latch counts as global proof.
- [ ] Exercise a signed indexed snapshot plus a bounded suffix, then compare
  with the full fold, including unresolved intents, every key epoch and
  terminal settlement. Benchmark the worst retained suffix and full audit
  verification separately. Admission must enforce the measured ceilings.

| File | Scenario and pass condition |
|---|---|
| `tests/test_recovery_journal.py` | Fault before append, after sync, on lost acknowledgement, at conflicting append, after DB commit and before confirmation. Include the same id twice, same id with different facts, two writers and a concurrent seal. Exactly one accepted logical operation or explicit refusal. |
| `tests/test_recovery_journal_format.py` | Tamper, truncate a suffix, reorder, substitute a deployment, replay a stale manifest, remove a required signature or introduction, skip a lane, rotate keys, corrupt a checksum, swap versions, overrun each bound. Require rejection before use and no sensitive output. |
| `tests/test_recovery_inventory.py` | Remove coverage of a real erase, token, ticket or connection path and plant a new unclassified event and a new unchained mutator. The inventory must fail each case. |
| `tests/test_recovery_protocol.py` | Extend the explicit-state model and simulator. Search two writers, a takeover, two parts, an issuer, a recovering controller, a stale controller and a second recovery. Check real traces against it on both databases. Kill at every durable boundary. |
| `tests/test_recovery_effects.py` | Start accepted, answer lost, callback committed, receipt lost, restore earlier than start. Retry with original and fresh keys and tokens on and off, through two instances. No second callback. Confirmed outcomes stay terminal. A prepared start without proof stays spent and unknown. |
| `tests/test_recovery_unavailable.py` | Full journal queue, S3 timeout, dead receiver, database stall, low disk and expired lease. A break-glass request has independent capacity. Errors are bounded and honest, protective latch persists, no new permission escapes and no network operation holds a database lock. |

A planted fault suppressing preparation, dropping a witness, accepting a replayed
start, trusting a stale tail, processing a grant during restore or reviving an
erased item must fail on a checked-in deterministic seed. Require a clean trace
with unchanged code for each seed. Bench the latency of preparation alone and
preparation plus confirmation, queue time and remote writes per thousand decisions.
Measure S3 versions, storage growth per day, transfer and restore-read volume.
A group of up to 256 operations must never delay an emergency append.

## Phase 5. Automatic recovery and the site drill

Implement the controller in the recovery image, with no serving entry point or
ambient provider credentials. Make each stage restartable. Use a durable external
run record and a lease with a monotonically increasing fencing token. Keep commands
in `cli.py`, `install.py` and `deploy/site/mendari-site` thin. Add tested examples to
`docs/operations/incident-runbook.md`, `docs/operations/upgrades.md` and
`docs/guides/install-at-your-site.md`. Retain the old manual procedure explicitly
for unenrolled deployments. A protected deployment refuses any bypass via legacy
`restore`, `rollback --restore`, startup, scheduled jobs or a different image.

### Archive and identity

- [ ] Extend `deploy/site/docker-compose.yml` and `jobs.sh` with a restricted backup
  identity, a WAL uploader, a physical base backup and verification, an independent
  receiver and an archive status probe. Keep the pinned server and client compatible.
  The receiving service is installed off the site machine. The synthetic CI receiver
  uses an isolated failure domain with separate storage, credentials and lifecycle.
  Stop the source **and remove its test volumes** before the restore. No production
  path or undeclared mount may be a candidate for the drill.
- [ ] Record a signed restore manifest at a demonstrably reachable coordinate.
  Capture the chain heads and open intents in a consistent snapshot. For Postgres
  bracket the snapshot by WAL positions, archive through a named restore barrier,
  and verify the recovered prefix on an isolated reader. Only advertise a cut
  whose exact snapshot, per-store hash and timeline have been verified. A commit's
  timestamp alone is insufficient. For a physical restore use a new data volume.
  Never replay a stale SQLite WAL over a restored database.
- [ ] Verify digests and object versions before processing archives. Pin executable
  images and trust roots externally, reject path traversal, link escapes and
  oversized or incomplete objects. Require least-privilege access. Do not restore
  administrator-provided SQL or commands from an untrusted archive. Retain the old
  log exports on the independent host. Verify the independent E5 export and the
  recovered database prefix separately.
- [ ] Track archive acknowledgements, heartbeats, unarchived time and admission
  credits by deployment. Cap concurrent in-flight work against the remaining credit.
  Exercise a quiet server, sustained traffic, upload stalls, disk pressure, timeline
  changes and retention of an upgrade copy. A report that says `protected` for a
  local-only dump, queue, unverified remote object or expired base fails the job.

### What one machine has now (2026-12-16)

Phase 4 (the journal and its keeper) is not built, so what follows is the part of this phase
that needs no new service, table, event or mark. It is off until an operator names a folder.

**Built.** `deploy/site/archive.sh`, the Compose services `archive` and `recover`, and
`./mendari-site archive` and `recover`:

- The database's log is received as it is written, with a base backup a day that is read back
  before it is kept. Retention is by days and by size, and never drops the last base.
- Each unbroken span of the log has its own folder. A break (the database went on without the
  archive) begins another span and is reported by the jobs until a daily run has failed by it.
- A database that is not the one archived (another took its place, or another site names the
  same folder) is refused, however long the archived one has been quiet: the archiver stops and
  writes nothing, and the jobs say why every minute. Only a recovery of a lost database and
  `archive off` end a span on purpose. `archive on` takes up an existing archive only where it
  holds a span of this database, or none.
- Who may connect is the template's `pg_hba.conf`, not the image's: from 127.0.0.1, where the
  archiver runs, only `mendari_archive` comes in without a password, and only to read the log
  and to `postgres`. The image's rules let the archiver in as the database's owner.
- A time counts as archived only once the server says the folder has flushed past it and the
  span has a base. The jobs check that each minute against 60 s, half the loss the ADR allows.
- `recover` replays to the newest moment or to a time, in a container with no network, refuses
  a log that ends before what was proved, and hands the result to the existing staged restore:
  verification, swap, new log name, hold, sign-out, checkpoint. It lists outstanding work last.
- Its record is durable before anything is replaced. Every later step resumes, and an ordinary
  start is refused until it ends. While the archive is on, no command starts an empty database
  in place of one that is missing.
- The database's password changes before the restored copy is swapped in, so an engine left
  running elsewhere with the old `.env` can no longer open it.
- A lost database whose archive cannot be replayed has one way out: `archive off --yes`, then
  `start` and `restore` of a nightly backup.

**Shown with Docker, beside a database of the site's own image and settings, with no engine**
(`tests/test_archiver.py`, about a minute; development observations on a loaded Mac): the rules
of who connects, from the archiver's place and over the site's network; that nothing is proved
while `pg_receivewal` alone is stopped (with the check removed, the test fails: proved 14 s
after the stall); that `archive-on` bounds the log kept to 4 GB and `archive-off` resets it (with
the setting removed, the test fails); that another database in the archived one's place is not
archived; and that a base taken after an erasure, a `VACUUM` and a checkpoint still holds the
erased row's bytes. Logs: `var/qualification/foundation-20261216/site-archiving/fixes/`.

**Where it departs from ADR-0040, for the owner to accept or refuse.** The ADR names
`archive_mode`, `archive_command` and `archive_timeout=30s`. This uses `pg_receivewal` with a
replication slot:

| | `archive_command` | `pg_receivewal` with a slot |
|---|---|---|
| What can be lost | Up to a segment or `archive_timeout`, and any queue | What was not yet flushed to the folder |
| Turning it on | A restart of the database | Nothing restarted |
| A folder that cannot be written | The server keeps its log until its own disk is full, then stops | The server keeps at most `max_slot_wal_keep_size` (4 GB) and goes on. The gap is reported |

The last row decided it: the archive must never stop the site. The other side of that choice is
that the site does not refuse new work when the archive falls behind, as the ADR asks of a
protected deployment (admission credits). That needs the engine to know of the archive.

**The drill.** `tests/test_recovery_drill.py` with `tests/support/recovery_world.py` runs the
real site wrapper, proxy, jobs and database in Docker. It seeds exactly 100,000 synthetic
events in two organizations and offers 12 decisions a second for 320 s. Then it removes the database and its volume, and a person's `recover` (typed
by the test) puts it back. The report and witness it writes are judged by
`scripts/check_recovery_report.py`, profile `site`. Each recovery is also cut at each durable
step of a lost and a live recovery, and `recover --resume` must end at a verified, serving site.

One run on 2026-12-17, on a development Mac loaded by other work. These are development
observations, not a qualification:

| Trial | Fault | Lost (acknowledged) | Loss, ms | Ready, ms |
|---|---|---|---|---|
| busy | database lost under load | 0 of 3,839 | 0 | 139,172 |
| before_acknowledgement | archiver paused 15 s before the loss | 166 of 3,839 | 13,820 | 150,791 |
| during_upload | lost while a base backup is being taken | 0 of 3,849 | 0 | 183,094 |
| idle | lost with no traffic | 0 | 0 | 179,344 |
| stale_cut | restored to 200 s before the loss | 2,375 of 3,839 | 197,895 | 237,670 |

All five trials are valid. The four held to the site's limits are within them (120 s, 1,200
decisions, 900 s), and stale_cut, past the limit of loss by design, is held to its protections
alone. The judge still refuses the report, for these reasons:

- Each trial has a manual step: a person types `recover`.
- `release_refused` fails in each: an action released before the loss could still be started
  after it.
- In stale_cut, everything protected after the cut is lost with it: the two revoked keys work
  again, the two erased inputs are back, the hold is gone and the two started effects can be
  started again. The probes that check them fail.

Logs: `var/qualification/foundation-20261216/site-archiving/drill-4/`, outside the repository.
That report names release `0.5.2`: it ran this branch's unreleased tree, whose package and image
digests it names. A drill now names such a tree by its commit (`0.5.2+g<12 hex>`), and the judge
takes a release only as that or a version.

**Not built, and why statement 9 stays open:**

| Open | What it needs |
|---|---|
| Independent recovery records | The journal and keeper of phase 4: another host, its custodian and keys, and new tables and event kinds (a writer mark). Until then, what was revoked, erased, held or started after the restored moment is lost with a database that is lost |
| External writer exclusion | A lease or fence outside the machine. The changed password stops an old engine on this database. It does not stop old receivers, or a copy of the new `.env` |
| A release interlock after a recovery | The ADR's (§ The effect boundary). Today an action a person released before the loss can still be started after it, hold or not. The drill's `release_refused` probe fails for this |
| Automatic start | A controller outside the machine. Today a person types `recover` |
| Off-machine, for real | A second machine or share, with its own custody. Tests use a folder on the same disk |
| The console | The System view does not show the archive. It needs an engine route |
| Erasure inside the archive | Not bounded by the retention. The log and the bases from before an erasure hold the input until the base before it expires, and every base taken after it copies the page that still holds the erased bytes until the database writes over it (`VACUUM` does not clear them). Rewriting the table (`VACUUM FULL`, which locks it) or a later base after the page is reused would end it; nothing does either today. Which, and when, is the owner's |
| A signed registry | Refused, as for a restore. A lost one cannot say what it last signed |

The remaining items below are unchanged.

### The permanent disaster scenario

Build `tests/support/recovery_world.py` with a controller, independent receiver,
workload witness and synthetic runner isolated from the disposable source. Require
this experiment in `tests/test_recovery_drill.py`. Run it first on
SQLite and isolated Postgres and then with the real site wrapper, proxy and jobs
in `tests/test_site_recovery.py`.

1. Create two organizations with overlapping object names. Seed an encrypted
   decision with evidence, notes, held text and an action, a linked shadow workflow,
   an open written round, a live client and API key, sessions and one-time claims,
   memberships, approvals, a pending invitation, active connection and registry
   versions. Include a second workload in `hash` mode. Verify the chain, make a
   signed external checkpoint, archive a base and at least one WAL segment after
   it (a later online snapshot for SQLite), and keep a later valid signed head
   outside the database.
2. Force a preparation before the chosen cut and its commit after the cut.
   After the cut, run one online action to completion, one that reaches the
   target then loses its receipt and one with a prepared start but no proven
   commit. Retain a prior offline token, a reviewer-confirmed action, a denial,
   a retryable decision key and an unresolved delivery. Drop responses and
   rotate the input hash key. The fake target durably counts invocations as well
   as effects so its own deduplication cannot hide a repeat call.
3. Erase the input and a different note, purge a batch and close a round.
   Remove a member, reduce roles, spend an invitation, rotate and revoke a key,
   replace client keys, revoke a client and both kinds of approval. End sessions,
   clear a connection, retire a promotion and a key, withdraw a ticket and a version,
   and set organization, digest and global holds. Keep a control unaffected by each
   scoped change. Include a hold lifted later and an old configuration attempting
   to bootstrap its first administrator again.
4. Drive traffic while the independent witness records every acknowledged decision.
   Kill the database process, then lose the source host, backup directory, local
   journal state and all source volumes. The independent controller detects failure
   and runs the installed recovery command with no interactive input or access to
   the original database. In a separate case deliberately select the earlier cut
   so every post-backup protection is absent from the restored data.
5. Restart the controller after every stage and midway through a reconciliation
   page. Race another controller holding an older lease. Prove zero externally
   reachable calls to an unreconciled target, including old cookies and tokens,
   registry routes, internal APIs, before middleware, through an idempotent retry
   and via a warm instance. A corrupt checkpoint or an unresolved gap leaves the
   system unready and the incident copy intact. Restoring twice, including from
   the earlier cut, cannot drop a tombstone or duplicate a recovery event.
6. Compare restored rows, events and effective permissions with the independent
   witness. Check removed sealed input and evidence, erased note salt and body,
   missing grading context, signed-out sessions, invalidated OAuth tokens, intact
   assertion and ticket denials, current account bindings, scoped and global holds,
   refused withdrawn agent, terminal and unresolved effects and no repeat target
   call. Check unaffected identities still have their intended limited access. Verify
   absence of canaries from restored readable data, exports, logs and monitoring.
   Historical encrypted backup bytes remain subject to backup expiry.
7. Verify chains and stop order again. Check the engine's fresh origin and the
   registry's fresh origin including original bridge semantics, key introductions,
   recalls, public statement uniqueness, the two independent log verifiers and an
   predecessor client with log trust pinned that must refuse the new origin until
   independently configured.
   Require a **new** signed recovery manifest even on a day already checkpointed,
   a successful post-recovery archive and journal append, and a routed authenticated
   read and held decision. Only now stop the recovery clock. A smoke test may use a
   deterministic local rule fixture. It cannot call a model or release anything.

- [ ] Include a restored registry cache with revoked and current versions.
  Race a pull and a signed withdrawal across a change of origin. A stale
  cache cannot restore automation or republish a withdrawn build.

### Required fault files

- [ ] `tests/test_recovery_erasure.py` checks the rows and canaries, with a missing
  subject, a mixed-mode history, a retired key, a reappearing subject and a forged
  scope. A missing target gets a durable denial. A supposed erase with no evidence
  never counts as a verified restoration.
- [ ] `tests/test_recovery_access.py` checks all access classes, server and CLI,
  including claimed roles and a fresh browser login. Prove `access end-sessions`
  alone is inadequate by leaving a live OAuth token in the negative control.
- [ ] `tests/test_recovery_log_origins.py` confronts the controller with a fork,
  rolled-back external pointer, missing preparation, old key, same-day checkpoint,
  same-size heartbeat and a lost public withdrawal. Require a fresh, genuine
  registry recall for an affected surviving version, with the public statement
  bound to its new source row. Also try a missing source or signer. A registry unable to prove its
  recalled set remains closed. A release with a mounted registry cannot count a
  partially ready service as recovered.
- [ ] `tests/test_continuous_archive.py` restores through a real WAL sequence after
  the base. Missing segment, wrong timeline, false acknowledgement, short base,
  retention mismatch, restored stale sidecars or an unverified remote checksum
  must fail. Run a second drill using only the post-recovery archive.
- [ ] `tests/test_recovery_progress.py` tests resume, ownership loss, duplicate
  completion, missing origin reservation, stale route swap and interrupted
  credential rotation. An interlock removed at any earlier stage must be detected
  by an external probe.

## Phase 6. Hosted deployment

This phase builds on [E5's hosted archive](e5-hosted-archive.md). The public
archive and private recovery storage must have separate permissions, keys,
lifecycles and visibility. Never lock application backups for the audit archive's
six-year period. Never copy real deployment data into a test environment.

- [ ] `tests/test_hosted_recovery.py` runs a deterministic control-plane double
  for Neon and the deployment platform. Exercise the history limit, paused compute,
  branch creation timeout after success, stale pooled connection, missing direct
  route, wrong project, unauthorized preview, warm function, scheduled writer,
  partial configuration update, failed promotion and stale DNS or route state.
  Reconcile by pinned deployment and branch identity. No production credentials.
- [ ] `tests/test_recovery_s3.py` simulates conditional creation, a lost response,
  a concurrent winner, duplicate versions, hidden current version, stale read,
  delete marker, wrong owner, wrong region, wrong prefix, bad checksum, short lock,
  unauthorized read or list and role expiry. The test must reject any public journal
  object or cross-read between the logger, application writer and restore role.
- [ ] Implement an external, explicitly invoked drill controller. It needs a
  pre-authorized synthetic Neon project, a disposable deployment, restricted
  temporary identities, a private repository and a separate E5 trust anchor.
  Check the exact scope before creating anything. Verify the restore range and
  heartbeat independently, recover onto a **new** branch using the direct route,
  reconcile before pointing the service at it, and prove the pooled serving route
  reads that branch. Repeat the permanent scenario. Simulate total loss of the
  source by revoking its connections. Never perform an in-place production restore.
- [ ] Exercise actual S3 version and retention reads, conditional conflicts,
  forbidden operations under a disposable prefix and independent replay of the
  journal. Report any retained locked test bytes, deletion deadlines, and cost.
  Confirm both E5 exports and trust roots. Remove disposable compute and mutable
  staging resources after collecting evidence. Do not create or shorten a
  compliance lock without separate authorization.

Local fakes prove control flow only. Do not advertise hosted recovery until the
live, authorized, synthetic run measures the configured environment end to end.
If history coordinates, fresh routing or the custodian cannot be proved, the result
is `blocked` with the exact dependency and failed stage.

## Phase 7. Keep the proof with each release

Add the jobs below to the CI and release workflows with bounded runtimes, offline
fixtures for pull requests and trusted pinned dependencies. Collect the protected
deployment evidence separately. A job must check its inputs, actual collected
tests, negative controls and output schema. Include the checks in
`scripts/status_checks.py` and test the workflow rules.

| Job | Principal commands once built | Required artifact |
|---|---|---|
| `policy-replay` | `uv run python scripts/replay_corpus.py --check` and the phase 1 and 2 tests on Python 3.11, 3.12 and 3.13 | Release and arithmetic matrix, all historical and candidate differences, no-policy, uncovered and invalid counts, coverage and resource ceilings |
| `release-contracts` | `uv run python scripts/contract_snapshot.py --check` and `uv run python scripts/check_contracts.py --predecessor auto` | Pinned baseline, per-surface compatibility report and exercised operation, schema and kind counts |
| `previous-suite` | `uv run python scripts/previous_suite.py --predecessor auto --layout expanded`, alongside `uv run pytest -m older` | Prior node ids and cohorts, per-open proof of layout, warm and cold writer counts, exceptions and negative control |
| `upgrade-rehearsal` | `uv run pytest tests/test_upgrade_rehearsal.py tests/test_layout_migration.py tests/test_layout_coexistence.py` and the real site image drill | Digests, marks, catalogs, recoverable point, elapsed time, point of refusal or safe rollback, forward repair |
| `recovery` | `uv run pytest tests/test_recovery_protocol.py tests/test_recovery_drill.py tests/test_continuous_archive.py` and `MENDARI_SITE_E2E=1 uv run pytest tests/test_site_e2e.py tests/test_site_recovery.py -n0 -p no:cacheprovider` | Independent signed drill report, stage timings, measured loss, protected-operation counts and immutable fault seeds |
| `recovery-hosted` | External controller against the authorized disposable project using the release image, followed by `uv run python scripts/check_recovery_report.py --profile hosted --require-live` | Measured hosted report bound to the released digest and independently read storage versions |

### What the drill judge computes

Use `mendari.recovery-report/1` with deployment profile, mode (`local`, `simulated`
or `live`), release and image digests, database versions, fixture shape and seed,
load, time source, fault, requested and actual restore cuts, independent evidence
hashes, counts, stage durations, probe outcomes and peak storage. Record only
counts, fixed codes and timings publicly. Keep the independent witness file and
bindings private. Do not accept a report written solely by the restored application.

For each trial let `A` be the unique successful decision acknowledgements observed
by the external workload driver through fault injection. Track late or dropped
answers independently. Let `R` contain the restored, verified decision ids with
matching digests, excluding the new probes. Count retries of the same logical
request once. Reject duplicate effects, divergent duplicate decisions, earlier
holes in a claimed contiguous prefix or a head that omits an acknowledgement
at or before the declared durable cut.

```text
lost_ids       = A minus R
lost_count     = size(lost_ids)
loss_seconds   = 0 if empty else fault_time - earliest_ack_time(lost_ids)
cut_age        = fault_time - last_verified_contiguous_heartbeat_time
ready_seconds  = last_required_successful_probe_time - fault_time
manual_steps   = all_human_interventions_from_injection_through_ready
```

Use one external monotonic clock for workload acknowledgements, fault and readiness.
Bind heartbeats to that clock and to verified database coordinates. Account for every
in-flight acknowledgement after the fault in a separate set. Require each successful
late acknowledgement to survive, or add it to the lost count and fail the trial.
A negative interval, absent heartbeat, absent probe, incomplete witness or missing
failure injection is an invalid run. No time is subtracted for investigation, key
retrieval, safety waits or a restarted stage. Report each run and the worst case.
Averages cannot hide a failed trial.

| Workload and gate | Site | Hosted | Protected SQLite |
|---|---:|---:|---:|
| Seeded events | 100,000 | 100,000 | 100,000 |
| Organizations | 2 | 2 | 2 |
| Successful logical decisions per second before fault | 10 | 10 | 10 |
| Maximum of loss window and verified cut age | 120 s | 300 s | 180 s |
| Lost acknowledged decisions at that load, maximum | 1,200 | 3,000 | 1,800 |
| Time through verified readiness under hold, maximum | 900 s | 1,800 s | 600 s |
| Revived credentials, missed erasures or holds, repeated irreversible effects, manual steps | 0 | 0 | 0 |

Run at least three timed trials per deployment with the ADR's hardware and size
profile, including a loss immediately before remote acknowledgement and one with
an upload in progress. Establish a full five minutes at the offered rate before
injection, with a separate idle-segment trial. Report offered, admitted, failed and
completed requests, latency and peak queue depth. An underloaded run is invalid,
including when the system shed enough requests to meet a time or count objective.
Run the deliberate stale-cut reconciliation case separately. It tests the restrictive
projection beyond the loss objective and does not count as a timed pass.

`tests/test_recovery_report.py` must reject an edited digest, impossible rate,
duplicate id, wrong deployment, old release, simulated data presented as live evidence,
one missed protection, a skipped probe, any manual step and a measurement one unit
above each limit. Require equality at the boundary to pass. Report local cold
start and provisioned-target assumptions and cost per 1,000 operations, per day of
retention and per complete drill. Unsupported deployments say `unprotected` or
`unmeasured` explicitly.

### Closure and remaining decisions

- **7** can close only for the named emitting release and tested population. Attach
  corpus checks, exact precision results, structural reason coverage, scans, privacy
  control and actual comparison with the predecessor. Report older unsupported
  records and any unrepresentable cohort separately.
- **8** needs all four published surfaces, the previous suite's layout proof, both
  stores' fences and a real return path for each supported transition. Record
  forward-only boundaries with the tested refusal and repair. Keep a contract
  operation disabled whenever the predecessor cannot be exercised.
- **9** needs automated, measured, off-machine recovery. Attach per-deployment
  reports and any configured but unproven deployment in the remaining work.
  Keep external operator approval to resume automation outside the recovery
  metric and visible in the runbook.
- Only then edit `docs/engineering-standard.md`. Each Held by entry must resolve
  to a real test or job. Lower `STILL_TO_HOLD` in `tests/test_engineering_standard.py`
  by the number of newly completed rows, recalculated at integration. Update the
  threat model, operations, API and agent guidance, changelog and build log.
- Release numbers and publication, independent keeper custody, hosting budget,
  keys and retention locking require deployment authority. The AWS archive choice
  and Neon's role are settled. No production deployment, new external account,
  irreversible retention commitment, policy change or release follows from this
  design alone.
