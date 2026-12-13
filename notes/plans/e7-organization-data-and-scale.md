# E7. Organization data and scale

Design for review, 2026-12-12. Read [ADR-0041](../../docs/decisions/ADR-0041-organization-data-and-scale.md)
with [the standard](../../docs/engineering-standard.md), [the program](../engineering.md)
and [the remaining work](engineering-completion.md). Rows 10, 11 and 14 stay
open. Everything described as a build, test file to add, job or threshold
below is prospective. The only new observations here are local and synthetic.

## 0. First change an engineer can make independently

**One test-only change.** Add a catalog comparison and two small regression
fixtures. Use the current stores, disposable files and in-process calls.
No product edit, schema or writer pin change, migration, key service, new
dependency, release job or infrastructure. No network access or credentials.
This slice can start after design review even while E6 is proposed.

1. Add `tests/support/data_inventory.py` and `tests/test_data_inventory.py`.
   Read `tests/pins/mendari-engine-5.json` and `mendari-registry-4.json` from
   the current marks. Compare table and column sets with each empty, newly
   created SQLite store and a shared file in both opening orders. Use a
   read-only inspector after close. Exclude only SQLite's internal objects.
   Prepare the same comparison for the existing isolated Postgres test
   fixture in stage 1. Record a skipped backend as missing evidence.
   Transcribe the appendix into an explicit test manifest keyed by store,
   table and column. Do not generate a default for a new column or depend
   on parsing this note in CI. Assert both directions. Mutate the
   **test inventory** to omit a field, duplicate a classification and add
   a spurious exemption. Each must fail. Keep the reader independent of
   production schema generation.
2. Extend the synthetic scenarios of `tests/test_store_improvement.py` and
   `tests/test_store_rows.py`. Give two corrected decisions distinct text
   markers, copy both with `evals/corrections.py` and
   `AgentStore.add_dataset(kind="improvement")`. Establish positive reads.
   Erase one source and advance the clock past the other's retention.
   Check original rows, the opened dataset, job and proposal paths and
   `verify(notes=True)`. Keep a second organization's case as a control.
   The final assertion requires no erased text. Isolate the specific
   outstanding assertion in a required gap report, with removal in stage 4.
   Assert the exact observed discrepancy and fail on any other result.
   When the gap closes, replace that assertion with the permanent zero-copy
   test. A known gap is never evidence of closure.
3. In a disposable registry make a claim, verify it, then add a nullable
   owner column **to the test copy only**. Demonstrate the predecessor's
   whole-row mismatch. Also demonstrate that computing the original exact
   projection recovers the committed digest and that changing an original
   field still fails. This protects the bridge design without touching
   production DDL. Preserve the historical fixture when the bridge lands.

Return the inventory diff, counts, exact uncovered cases and a command for
each reproduction. Keep fixtures small enough for the ordinary suite.
A follow-up, also independent, seeds 10,000 events and develops the measurement
harness in section 6. Scaling, policy experiments and secret handling are
outside the first change.

### Stage 0 observations, 2026-12-12

Run `uv run pytest tests/test_data_inventory.py tests/test_store_improvement.py -k 'data_inventory or denied_copies'`
with the disposable Postgres fixture enabled. Both SQLite and Postgres
matched the two catalogs below, separately and in both opening orders.
Every physical column has one initial classification. Of 592 columns, 91
require content checks, 126 identity checks, 292 scalar checks and 83
numeric checks. The classifications direct subsequent tests. They do not
establish which values can be erased.

The registry test confirmed that a nullable owner column breaks the /4
whole-row digest on both backends. The explicit original projection still
verified, and changing the display name failed the comparison.

**Original erasure gap at be37dec5.** On each backend, one request and one scheduled-age
purge removed both encrypted source inputs and their notes. The sealed
improvement dataset still yielded both cases. Both proposed tests ran,
a job queued before erasure completed both cases, and a second dataset
accepted both stale cases. Another organization's source and dataset were
unchanged. Chain verification with notes passed. The proposal response
contained no input text. This is internal retention and reuse. Stage 4
must replace this exact discrepancy check with assertions of zero retained
copies and no use after erasure.

### Source checks at the existing writer mark

The application now refuses the whole improvement dataset when any source
is missing or fails validation. A queued evaluation checks before dispatch,
progress and report publication, including a report-only retry. A comparison
checks both source references. Historical reports remain intact. Tests moved
one source and then the job digest between preparation and each locked write.
The attempted calls were counted once and no changed result was published.

Ordinary uploads keep their unchained progress write. For improvements a
read followed by an unchained save could publish after an acknowledged
erase. The save takes the same chain lock as erasure and checks the verified
head in its opening. It reads the claimed job with NOWAIT, compares the exact
prepared step, then sends one write with COMMIT. JSON serialization and
source validation run before the lock. On a moved head it rechecks eligibility
within the existing save deadline. It never repeats paid calls to refresh a
check. A superseded worker may settle only its own usage.

The case is the admission unit. A provider can finish a repeat or retry for
an admitted case after erasure. Check again before starting the next case,
including after a worker restart. Record attempted case reads and measured
usage even when the result cannot be published. Improvement claims preserve
the need for explicit `pay_again` consent if a worker loses a paid result and
cannot commit its pause. A terminal refusal and the owning worker's usage
commit together. A confirmed commit cannot be charged again on a late error.
The protected progress write checks the 1 MiB bound before taking the lock.
An oversized save fails the job without publishing a partial report.

At engine `/5`, `store_job.created` commits the owner, creator, job, target
and dataset SHA-256. It omits the dataset id, name, kind and case count.
Resolve the reference again on each slice, report retry and both sides of
a comparison. A stored dataset must predate the job. Check its event, check
report, actual bytes, name and exact full case count. The first slice's
header describes that slice. The final ledger describes the full dataset
and the ordered prefix actually decided. Before comparing, verify each
saved report's run, result digest, ledger digest and counts against the
original `eval.recorded` commitments and that side's own rows.

Before another dispatch, require one saved line and one nonnegative integer
latency per completed case. Rejoin the lines in manifest question order.
Match every truth to its source label and check the outcome,
recommendation, critical membership, subgroups, usage and answers. A case
without a label still counts toward outcomes. Refuse an invalid prefix
before admitting another case. A report-only retry checks the same evidence
without constructing a provider.

Check the first slice's model list against the answers in that slice, in
order of first appearance. Later cases may introduce more models. The
provider slots, variants, types, configured models, policy and other fixed
header fields must agree across slices and with the committed ledger. A
deployment may choose a variant where the job did not name one. Use the
historical selection for a finished job and require a resumed slice to
match it and the target agent. Check the latency summary against the saved
samples. Render each side's figures from its committed result alone. The
optional `comparison` and `figures` blocks are outside that digest. Leave
the original report and ledger untouched.

At `/5`, neither event commits the link between a job and its report. The
configuration, first header, latencies and `run.job` can expose a conflict,
but these fields are mutable. If two jobs fit both event histories and all
surviving evidence agrees after a coordinated exchange, the original
pairing cannot be recovered. The checks also cannot authenticate an
otherwise plausible prediction in an uncommitted slice. A durable link
requires a future writer change.

Keep an unrelated extra key on a 0.3.1 reference, for example `label`.
Refuse duplicate members, competing selectors, contradictory counts and a
source created after the job. Keep old uploads classified as uploads.
Reject recognizable corrections and feedback exports in ordinary uploads,
agent files, edits and named job inputs, including on reopening an old
version. A declaration named `improvement` can still hold ordinary test
cases. Identical bytes alone cannot prove which of two otherwise
indistinguishable historical references was used. When the available
evidence conflicts, withhold reuse and build a fresh job from verified
sources. A durable source identifier needs a future migration. Never
invent one for an old event. Copies with all markers removed still require
separate controls. Older decisions with a null digest column still need
the deciding digest from their authenticated record.

The unchained claim reads the kind of the locked job's referenced dataset
by id and owner. Verify that classification again before dispatch. Library
calls on reviewed cases need the scoped requester or an explicit reader
where no requester is bound. A caller cannot substitute another reader or
use the job creator as a default. An expired improvement claim needs payment
consent even if an old writer left it without the reviewed prefix.

Retry each batch of attempted reads independently, within one save deadline.
A confirmed batch stays final. If a later batch cannot commit, refuse
publication and preserve the paid pause. A proposal whose usage cannot be
written reports the unkept calls even on source denial. After supersession
the previous worker reports the whole cases it lost and settles only its own
usage. These checks give no durable receipt for a process killed between
dispatch and the audit write.

On the two-backend, 26-case consumer run the additional protected save had
one statement under the lock, seven returned rows, 17 parameters and 2,130
parameter bytes at the measured maximum. Its three shapes cover progress,
usage with progress, and usage alone after a lost claim. These are observed
fixture costs. All earlier lock limits remain unchanged.

The review corrections were also exercised with 501 synthetic reviewed
cases on SQLite and Postgres 16.16. Both versions used the same explicit
reader and the normal 500-event batches. Inject a late busy response after
the first batch commits, then refuse the next write once before commit.
The dependency at `ddb91563` recorded 1,001 reads. The corrected run recorded
501 reads in case order, counted all 501 simulated calls once and produced
one report. Both chains verified. The regression tests use a smaller batch
to exercise the same interruptions. A separate Postgres test drops the
connection after the server confirms the first batch committed.

In that 501-case trial both versions sent one statement per chain write.
The largest read batch returned 1,005 rows including the opening, with
3,500 parameters and 122,500 parameter bytes. The guarded progress write
returned seven rows with 17 parameters and 196,374 parameter bytes. The
claim on the unchained pool took four trips in place of three for the extra
owner-qualified kind lookup. These are workload observations outside the
small fixture baselines. They establish no scale or latency guarantee.

The focused review run against the dependency merge covered all 199
changed statements and 86 branches. The 71 observed Postgres lock sites
passed their existing limits. The protected save reached 2,139 parameter
bytes in the final suite and 2,140 in the separate consumer run, 9 and 10
bytes above the small fixture's 2,130 within its 64-byte tolerance. Its
statement, row, parameter and shape limits held. No baseline was edited.
Cached releases 0.1.2 through 0.5.0 supplied jobs on both backends. The
reader completed queued and report-only jobs on valid data, compared
their reports in both orders and refused marked legacy agent files and
uploads without changing the stored reports or upload kinds.

The job evidence tests in `tests/test_job_evidence.py` also exchange the
report references of two variants with identical inputs and latencies,
interrupt a paid slice and alter its saved progress, and inject comparison
counts outside the result digest. At `2c32bd01`, 222 focused tests passed
on SQLite and isolated Postgres 16.16 with one worker and synthetic data.
The coverage run exercised all 148 changed statements and 28 branches
relative to `ef36ba75`.

A separate local compatibility check used four jobs for each of twelve
cached releases on each backend. Each job covered the first three of twelve
synthetic examples. The reader resumed a partial slice, completed a queued
job and a report-only retry, and compared each with the finished job in
both directions. All four ledgers matched the older writer's bytes and the
original report remained unchanged.

The original batch-5 references contain ordinary upload bodies labelled
as corrections without source decisions. The test preserves their digests
and requires refusal. The full row comparison now uses three resolved
synthetic reviews. The new `reviewed-*` fixtures came from the previous
writer at `be37dec5` loaded from a Git archive into a separate interpreter.
The candidate matched every row on both databases.

Independent synthetic inspection still opens the two stored cases. The
benchmark reports these separately from application access. Durable denial,
reader drain, migration to source-linked storage, cleanup and restore checks
remain required. No change here grants deletion guarantees for older
processes, already admitted requests or retained backups.

### Evidence on the baseline

On `fe4493bf`, Python 3.12.12 and SQLite 3.50.4, fresh engine and registry
catalogs matched their pins by table and ordered column name. Both opening
orders on a fresh shared file gave the same union of names and declared
types. The pins alone cannot establish what is retained inside each value.

| Catalog | Tables | Columns | Tables with literal `org` | Event kinds in pin | Documents in pin |
|---|---:|---:|---:|---:|---:|
| Engine /5 | 52 | 411 | 31 | 65 | 18 |
| Registry /4 | 28 | 184 | 6 | 29 | 3 |
| One shared database | 79 | 592 | 37 | 94 store and kind pairs | 21 |

The shared definition is `rate_limits`, three columns. Validate it once
physically and once for each store's callers. The program's original count
of 45 engine tables predates these pins. Refresh from the actual merge base
and each supported predecessor at implementation time.

Two local probes establish why the first fixtures matter.

- With the synthetic triage fixture, the first two bodies of
  `tests/test_store_improvement.py`, `ids.seeded(41)`, the test-only
  encryption policy of `tests/test_store_rows.py` and a fixed UTC clock,
  two reviews produced two sealed cases in one dataset. `erase_input`
  removed one source and its note, reporting `still_in_chain=False`.
  On the following day `purge(0, source="command")` removed one more input
  and one note. Live source inputs and notes were both zero. Both case
  bodies remained readable via `dataset_records`. Full verification with
  notes passed after both operations. This probes internal storage, with
  no assertion that a route returns those bodies.
- One `RegistryStore.claim` produced two events and verified. After adding
  nullable `org TEXT` to `hub_namespaces` in that temporary file, read-only
  verification reported `1 of the namespaces changed since their chained event`.
  `hub/registry.py:ROWS` has 16 hashed families, 13 without a literal
  `org`. `hub/publications.py:row_sha` hashes the entire supplied mapping.
  Selecting the original columns recovered the `namespace.created` event's
  row digest. A changed `display_name` then failed that comparison.

A local handle reported `PRAGMA foreign_keys = 0`. The small SQLite plan
for the owner-filtered pending priority sort used `decisions_queue` for
status and a temporary B-tree for ordering. Recheck both at the trial sizes.
These probes included no Postgres, pooler, hosted system or scale measurement.

## 1. Inventory by table and ownership

The following is the starting classification of **all current relations**.
Every relation except the explicit global list is to receive forced policies
on Postgres, even if only a control function can access it. Treat a mixed
relation as protected until it is split and proven global. Keep `org` where
it already means owner. Use a separate owner field when the existing column
has a protocol meaning. Use a checked discriminator for person, deployment,
namespace, site and organization scopes. Do not encode authority as an empty
string, a null selected by the caller or an arbitrary organization called
"system".

### Engine

| Tables | Source of ownership and required access |
|---|---|
| `organizations`, `memberships`, `invitations`, `access_requests` | Organization id itself or explicit organization. Only the person resolver may enumerate their memberships across owners. Preserve a pending email binding and the last active administrator. |
| `users`, `smart_sessions` | A person can span organizations. Restrict identity rows to the resolver and checked membership joins. Split session kinds as described below. Attach selected owner when one exists. |
| `api_keys`, `oauth_clients`, `oauth_tokens` | Principal registration owns each credential. Backfill tokens from clients and bind version. Pre-authentication gets an exact presented-credential lookup, without table browsing. |
| `decisions`, `decision_inputs`, `feedback`, `notes` | Decision owns input, details, ratings and notes. Check existing note owner, replacement rating and all workflow parents against that owner. |
| `governance_approvals`, `registry_approvals`, `automation_holds` | Approval and local hold use their recorded owner. Only explicit deployment authority writes or lifts a global hold. Its effect is visible to every covered decision. |
| `audit_events`, `log_leaves`, `log_walked` | Derive event ownership by kind and subject. Validate log stream separately. The walk contains all streams and counts, so restrict it to the integrator and verification. |
| `eval_reports`, `written_rounds`, `written_items`, `written_assignments` | Check report owner, round, item, assignment, user and membership together. A grader gets only a live assignment under the existing separation rules. |
| `agent_connections`, `store_keys`, `store_pins` | One owner's agent connection, public author keys and registry pins. Restrict token opening to sending to the bound endpoint. |
| `store_versions`, `store_files`, `store_uploads`, `store_upload_parts` | Version and upload have owners. Join parts to upload. Split content-addressed files by owner, including pre-admission staging. |
| `store_datasets`, `store_jobs`, `store_promotions`, `store_proposals` | Validate owner of all related versions, reports, cases, promotions and job slices. Author rights alone do not grant input reads. |
| `usage_ledger`, `org_usage`, `store_usage`, `monitor_days` | Owner on actual counted work or monitoring claim. Preserve the local day, lease and per-owner limits. |
| `principal_usage`, `rate_limits` | Control-only atomic operations. Preserve principal-wide caps across memberships and pre-auth IP or client buckets. Tag owner-specific records at creation. Never parse an arbitrary bucket string as authority or split a global cap into fresh per-organization quotas. |
| `idempotency_keys`, `idempotency_parts` | Match owner, authenticated principal and lookup hash. Validate route, fingerprint, assigned ids, generation and parent. No raw request key or answer. |
| `alert_deliveries`, `settings` | Split local and deployment alerts. Keep delivery and fixed aggregate access restricted. Classify every setting key and prefix. Isolate first-admin membership, rotation, known and retired keys, hash epochs and future owner metadata from deployment facts. |
| **Global exemptions** — `audit_checkpoints`, `checkpoint_statements`, `log_heads`, `log_tiles`, `capability_versions`, `deployments`, `provider_usage`, `system_runs` | Only shared head statements or hash tiles, capability and deployment configuration, deployment-wide provider totals and fixed run codes. No tenant rows, free-form payloads or tenant listing. Audit the actual provider fields. Move any owner-specific value to a protected relation before exemption. |

Resolve decision kinds via `decisions.id` and administrative kinds via
`SUBJECT_TABLES` in `core/audit/_schema.py`, including `organizations.id`
and deployment holds. Keep person notices private to their principal even
when the payload records the organization in use. Limit deployment kinds to
the enumerated operations. Do not hide a global stop, omit an event from
the integrator or turn a personal notice into an organization-wide read.
Verify historical exceptions explicitly. Reject an unknown mapping, conflict
or orphan before activation. Claims-mode organization ids can be valid
without a row in `organizations`. Use a separate checked owner directory
for integrity if needed. Creating a membership or a grant is never a backfill.

### Registry, standalone and mounted

| Tables | Source of ownership and required access |
|---|---|
| `hub_namespaces`, `hub_claims`, `hub_keys`, `hub_key_revocations` | Resolve the approved, pending or refused claim, or a separately proven operator-created legacy namespace. Key and revocation follow namespace. Preserve key uniqueness across roles. |
| `hub_publisher_tokens`, `hub_token_use` | Token's owner, organization and namespace checked together. Use follows the exact token. A publisher cannot read its neighbors' credentials. |
| `hub_versions`, `hub_archives`, `hub_acceptances`, `hub_yanks`, `hub_deletions`, `hub_reviews`, `hub_evaluations` | Resolve through namespace and version, including unlisted, deleted and recalled versions. Keep reviewer authority separate. Restrict public results to checked projections. Split staged archives and retained bytes by owner and namespace. |
| `hub_sites`, `hub_site_keys`, `hub_site_nonces`, `hub_tickets`, `hub_ticket_corrections`, `hub_site_reports` | Derive from site, signer and original ticket. A reference to a listed publisher version grants no access to the site's private rows. Verify correction and supersession links within the site. |
| `hub_events`, `hub_log_leaves`, `hub_log_walked` | Resolve the subjects and committed rows for each kind. Namespace, site, registry-private and public projection have separate rules. Keep the walk, including stream names and recalls, restricted. |
| `hub_idempotency`, `hub_idempotency_parts`, `rate_limits` | Same retry and limiter invariants, with store and principal purpose bound. Include unused shapes without claiming that pending routes implement replay. |
| **Global exemptions** — `hub_log_heads`, `hub_log_tiles`, `hub_meta` | Shared signed heads, hash tiles and closed registry metadata keys only. No grant over event payloads. |

Add the new head relation to the global list only with its fixed row shape
and trigger-only writes. Protect every new owner directory, mapping, key,
lineage, deletion, staging and work table by default. Include E6 objects if
and when they exist. A table holding multiple owners in a serialized map
must be split by owner or accessible only to the specific control role under
forced policy. Each exception needs a reason, allowed columns, producers
and a negative test. No catch-all prefix exemption.

For duplicate files and archives enumerate **all** live references before
copying bytes. Recompute digests, retain evidence for withdrawn or deleted
versions, classify orphans and quarantine ambiguous rows. Deduplicate only
inside the new owner boundary. No existence probe, read or purge by bare
digest. Recheck the live reference when admitting or deleting a staged
object. Measure extra bytes, quota effects and the two-organization race
where one withdraws while the other uploads an identical file. A registry
archive already names a specific version. Verify its name and namespace
from the archive and version record before assigning ownership.

Audit queries that assume the caller sees a complete relation. Replacing
the write head alone misses several cases.

- `AgentStore._purge_candidates` reads a high-water sequence and a set of
  referenced files. Until physical separation, only a complete scan can
  classify an orphan. After separation double-check the scoped references
  since the snapshot before deletion. Apply the same rule to
  `RegistryStore.purge_archives`.
- `hub/publications.py:approval_reads` checks the **global** neighbours
  of an event. A namespace filter changes those neighbours. Give that
  operation a restricted integrity check returning the required link facts
  without another publisher's payload. Include a private site event
  immediately before and after a source event in the regression fixture.
- Preserve the global review ordinal in `RegistryStore.review`, the
  public count in `RegistryStore.head`, the bridge cut, log lag, system
  health and checkpoint checks through fixed projections. Independently
  compare each with an authorized whole-store read. Retain the distinction
  between per-owner and global totals.

For a public registry read require an explicit listing fact derived from
the checked history and state, including the legacy no-claim case. Do not
let RLS turn the absence of a visible pending claim into approval.
Preserve `hub/log.py`'s distinction between public payloads, visible labels,
private entries and whole entry bundles. A tile containing a hidden entry
is withheld whole. `site.ticket_issued` and `report.shared` stay out of the
publisher stream. Exercise signed site counts, private source evidence,
withdrawals and missing public events separately. Keep the original registry
/4 bridge sequence, even on a later recovery.

## 2. Prove the database design before choosing the migration

Use fresh Mendari-only fixtures. Future Postgres trials use the pinned
`tests/baselines/postgres.json` image and transaction-mode PgBouncer, with
real non-owner logins. A schema created by the existing superuser fixture
alone cannot test authorization. Give a separate inspector the expected
complete row set. Use no shared database, production copy, provider or
deployment secret.

### Trial A. Scope and reuse

- Compare the current implementation, a setting-only negative control, an
  authenticated binding and the fixed-login control in ADR-0041. Reproduce
  [T5](e3-trials/t5_row_security.py) in the real `Backend` paths. Demonstrate
  that changing a plain custom setting cannot change the permitted owner.
  Verify the binding primitive and its dependencies on stock pinned Postgres.
  Test issuer, audience, login, transaction, expiry, scope substitution,
  refresh and revocation. Do not assume a managed extension, an available
  signer or support for a pooler's role mapping.
- Seed A, B, a person with both memberships, a person with none, operator,
  reviewer, two publisher namespaces and an independent reporting site.
  Include equal natural keys, identical bytes, an unclaimed namespace, a
  refused one and a global hold. Exercise every applicable relation with
  missing predicates, direct reads, joins, counts, prepared reuse, inserts,
  update of owner and parent, upserts, deletes, returning rows, public views
  and functions. Check both the reply and independently observed effects.
  Compare denied and absent responses including constraint failures. No
  cross-owner value, identifier, count or existence diagnostic may escape.
  Keep only the documented shared volume and public facts.
- Force A → B → unbound → A on one physical backend, and alternate backends
  across one request. Include commit, rollback, aborted transaction, cancelled
  opening and body, lease timeout, savepoint rollback, cut commit, reconnect,
  worker thread reuse, stream disconnect, sign-out and membership switch.
  Cover `session` with string, list and plain openings, snapshots, `atomic`,
  counter, unchained, read-only, `reading`, ping, open, retries and terminal
  status lookup. Include the reader writes in `_sessions`, sign-in limits
  and `_operations`. Confirm the actual login, grants, scope reset and no
  connection leak directly and through the pooler.
- On SQLite run the same corpus on file, reopened file, pooled handles where
  supported and memory. Try direct base access, qualified names, view
  replacement, attachment, trigger changes, replace-on-conflict deletes,
  cached statements reused after a scope change, conflict and returning
  paths. Test `PRAGMA foreign_keys` on checkout, `foreign_key_check` after
  migration, authorizer failures,
  statement cache and WAL recovery. A raw privileged verifier is a separate
  handle and must never be lent to a request.
- Preserve membership, claims and machine semantics with
  `tests/test_two_organizations.py`, `tests/test_two_organizations_memberships.py`,
  `tests/test_chain_orgs.py`, `tests/test_log_tenancy.py`,
  `tests/test_registry_claims.py`, `tests/test_registry_log.py` and
  `tests/test_registry_pull_log.py`. Add the missing SQL probes independently
  of route guards. Plant a missing policy, wrong owner and a permissive
  second policy. The test must detect each.

### Trial B. Head and impossible rows

The [chain-head experiment](e7-head-trial.md) and
[row examples](e7-row-trial.md) passed together on SQLite and direct
Postgres at `acc95e88`. They use disposable projections. The product
catalog, pooled role behavior and production lock costs remain open.

Drive two owners, two instances and both chains with single and multi-event
inserts. Include an input-hash epoch with a decision, a stop during a keyed
call, a lost commit acknowledgement, a fenced claimant whose usage still
counts, a zero-row guard, an abandoned identity sequence, a re-opened log and
a registry approval issuing several statements. Compare every committed
prefix with an independent fold. Inject a stale head, wrong count, missing
head, divergent predecessor, out-of-order row and trigger failure. No head
advance on rollback. No second effect. Validate global holds again inside
the lock. Preserve one ordered insert and read back actual generated ids.

Build a fixture per row rule in the ADR. Insert a valid row, violate one
invariant at a time and assert a specific database refusal, rollback and
subsequent valid operation. Include SQL NULL, wrong storage class, empty
and overlong ids, non-finite numbers, malformed JSON and closed enums.
Exercise old nullable fields on real historical fixtures. Distinguish policy
denial, constraint refusal, duplicate, stale claim, transient wait and
`WriterFenced` on both backends. Capture the database, pooler and client
diagnostics with synthetic markers, including failures at commit.

| Change | Implementation check |
|---|---|
| Parent integrity | Add indexed unique parent pairs and matching owner-qualified foreign keys. Enforce the same scope in JSON references through normalized links or a bounded checked write. A workflow follows only earlier decisions of that agent, owner, run and shadow mode. Do not force one version across steps. |
| Row shape | Generate legal domains from `core/spec.py`, `core/written.py`, `evals/store_jobs.py`, `core/idempotency.py` and registry declarations. Check explicit null branches, 0/1 flags, paired times and actors, byte and counter bounds. SQLite needs explicit non-null text keys and storage-class checks. |
| Transition authority | Deny owner changes, event edits, backwards epochs and reopened terminal states. Test stale job claims, competing releases, repeated starts and one final receipt. Preserve permitted `unknown` settlement. Preserve a hold and a review racing the same decision. |
| Invariants across rows | Rehearse parents and children created together, updates and deletions in the same `commit_with`. Verify guard short counts and atomicity on both SQL dialects. Do not introduce a blocking foreign-key lookup behind a stalled row while holding the chain lock. Use bounded opening locks or redesign the dependency. |
| Rollout | Catalog every violation by rule, format generation and count only. Validate existing rows before enforcement. On Postgres stage and validate eligible foreign keys and checks, plan index lock time separately. Rehearse a bounded offline SQLite rebuild with byte parity, indexes, triggers and sequence state preserved. Quarantine ambiguous history, never coerce it. |

### Trial C. Bridge, populate and activate

1. Rebase on the actual release and E6 status. In a compatible reader first,
   freeze historical registry row projections by committed kind and format,
   including `record_event`, `_projection_problem`, `_verified`,
   `hub/publications.py` and all checks of signed source rows. Eliminate
   accidental `SELECT *` dependencies. Test the predecessor with its own
   code on the proposed new layout. If it hashes added columns, keep new
   owner mappings in separate protected relations for staging, or defer
   in-row additions to a fenced activation. No waiver based on null defaults.
2. For older commitments select the exact former columns. For new ones
   version and commit the ownership projection. Authenticate the mapping
   independently for old rows and verify it against parents. Do not choose
   a historical format from an editable `writer` value alone. Preserve all
   original events, signatures, commitments, bridge and `AfterDDL` attestations.
   Compare `tests/test_registry_row_projection.py`, `tests/test_registry_rows.py`,
   `tests/test_registry_migration.py` and `tests/test_older_registry.py`.
3. Only after a named, pinned expansion, populate by stable key with a
   watermark, bounded bytes and rows, transactional progress and a final
   catch-up for concurrent writers. Validate ownership, orphan counts,
   duplicate references, digests, ACLs, both heads and complete verification
   after drain. Refuse an unrecognized partial catalog even with the right
   mark. If ADR-0040's compatible expansion is unavailable, use distinct
   fenced generations, including for expansion, under ADR-0028.
4. Freeze old credentials, background processes, direct clients and signers.
   Verify a recoverable cut, then activate constraints, grants, policies,
   head trigger, pins and equality fence in the migration transaction per
   store. Block both mounted stores between transactions. Prove old binaries
   started cold and kept warm cannot serve or write, including unchained
   work. Simulate a crash at each boundary and a failed ordinary rollback.
   A later cleanup needs predecessor proof, a recovery image and independent
   authorization. No table drops on open.

Exit only when catalog and data comparisons agree on fresh, upgraded and
co-located stores, every tested unauthorized read and write exposes zero
foreign rows and a successful probe for every authorized role saw its own
data. Preserve the budget tests in section 6. Report unsupported deployment
forms separately.

## 3. Key migration and fault matrix

Prototype the scoped provider with synthetic keys before changing any reader.
Test wrap, unwrap, rewrap, authorization, version lookup, revocation and
signing through the same interface. Distinguish unavailable, unauthorized,
unknown epoch, invalid authentication tag and permanently destroyed. Never
log a manager response. Prove separation with A and B using the same row ids
and purpose names. A swapped envelope, owner, column, associated data, key
reference, wrapped key, nonce or tag must fail closed.

| Current source or consumer | Work required |
|---|---|
| `core/phi.py`, `core/audit/_base.py`, `_chain.py`, `_write.py`, `_notes.py`, `_rotation.py` | Migrate `MENDARI_PHI_KEY`, `MENDARI_PHI_READ_KEYS` and `MENDARI_INPUT_HASH_KEY` out of the process environment. Replace the process-wide last epoch and deployment-wide retirement lookup with owner and purpose checks. Support old reads only under an explicit legacy grant. Never wrap the same old shared key once per organization and call that separation. |
| `core/accounts.py`, `core/idempotency.py`, `server/app.py`, `server/idempotency.py`, `_review.py`, `providers/upstream.py` | Separate email, case, arguments, retry and recovery identities. Keep input epochs historical. Update early lookup, middleware, reservations inside the write, takeover, release and replays together. A changed fingerprint under the same scoped key is still a conflict. Keep old retry comparison through expiry and natural action comparison for its full life. |
| Checkpoints, releases, logs and registry | Remove environment seeds for `MENDARI_CHECKPOINT_KEY`, `MENDARI_RELEASE_KEY`, `MENDARI_LOG_KEY`, `MENDARI_LOG_NEXT_KEY`, `MENDARI_REGISTRY_LOG_KEY`, `MENDARI_REGISTRY_LOG_NEXT_KEY` and `MENDARI_REGISTRY_SIGNING_KEY`. Distinguish public introductions and previous verification keys from secrets. Migrate the walk MAC and future archive bundle lookup key independently. Keep site/publisher private signing and site commitment secrets under their own custody, never in the registry. |
| Service and operator credentials | Cover `MENDARI_ALERT_SECRET`, webhook URLs, `CRON_SECRET`, OIDC and SMART client secrets, `MENDARI_BULK_PRIVATE_KEY`, agent and registry tokens, `MENDARI_KEY`, `LLM_API_KEY`, `AI_GATEWAY_API_KEY`, platform tokens, database passwords and credentials embedded in pooled and direct URLs. Inventory SDK discovery, external runners, installer, wrappers, subprocesses and templates. Keep bearer lookups hashed, credentials shown once and public keys public. |

Use an isolated one-time import from a protected channel into the manager.
Verify legacy ids against each retained encrypted row, never by printing
values. Install readers before the new envelope writer. Partition the scan
by owner and kind and track old, moved, concurrently deleted, skipped,
invalid and still needed for restore. Begin with the current 200-value
rotation page, reduce by encoded byte budget before loading data, preserve
the existing write bound and documented single-value exceptions. Remove
unbounded collections in `phi_check` and resumable failure reports. Before
dropping legacy access require zero unexplained rows, equivalent plaintext
commitments and a verified current-only pass after a restart and a backup
drill. Do not claim scoped cryptographic destruction while shared legacy
copies still open.

Test two writers across activation, read-while-rotating, erasure after
preparation, an empty retiring epoch, competing targets, expired lease,
old restored database, stale process cache, manager denial, timeout, restart,
cache pressure and a lost response before and after each durable step.
Verify no cross-owner access, fallback, repeated upstream draw, duplicate
start or reissued permission. Keep usage when E4 requires it. Preserve
independent stop authority during an outage and exercise a stale signing
worker beside a current one. Replay the same tests after a second restore.
Extend `tests/test_rotation.py`, `tests/test_idempotency.py`,
`tests/test_replay_matrix.py`, `tests/test_effect_receipts.py`,
`tests/test_release_tokens.py` and `tests/test_log_walked.py`.

For the cache trial cap each process at 256 live versions, 4 MiB of total
entries and eight simultaneous manager requests. Vary cold delay through
0, 10, 100 and 500 ms, inject a hung call, and drive more owners than slots.
Bound the queue and coalesce only identical authorized requests. Measure
the worst delay to stop a former reader after revocation, under partition
as well as normally. Derive lease lifetime from the allowed revocation
window and the longest supported operation. If they cannot both hold,
require a renewable lease with fenced expiry or refuse that operation.
Report data-key unwraps, scope authorizations, signatures and durable
preparations separately, including call counts and price per million.
These are trial parameters. Selecting a manager and a revocation window
requires operator evidence and approval.

Test an instrumented child and its descendants with a clean environment.
Compare the full names and **decoded** values with planted synthetic keys
including base64, hex, PEM, JSON and URI encodings. Check CLI output,
reports, logs, exception chains, traces, temporary files and deployment
templates. Only fixed class names and counts leave the checker. Block
inline material even beside a valid manager reference. A mocked adapter
proves the client protocol only. Hosted and disconnected-site claims require
separate, authorized disposable installations, including proof of recovery
and revocation enforcement.

## 4. Inventory by content and lifetime

Use one entry per `store, layout, table, column, nested path or variant`.
For each list source and writer, owning and reading principals, encoding,
maximum bytes, key purpose or reason none, retention clock and boundary,
copy destinations, erasure operation, proof, allowed residual and test.
Every column in the appendix must resolve exactly once per variant. Even a
counter, identifier, label, path, blob or apparently empty table needs a
rule. The following groups define the starting dispositions. Split them
into individual assertions. Unknown fields and unreviewed dynamic keys fail.

| Location | What to exercise and what may remain |
|---|---|
| `decisions.record` and scalar decision columns | Input and answer evidence can be immutable under `off` full. Probe answer values, provider/model data, resource labels, issues, reasons, errors, rules, coverage, site codes, EHR declarations, workflow and governance fields. In protected records admit only checked metadata, labels, ids, measurements and commitments. Prove the actual retained bytes. Include E6 replay members if introduced. |
| `decision_inputs.ciphertext`, `decision_inputs.details` | Distinct `input` and `details` seals for raw JSON, narratives, attachments, nested values and evidence. Delete the row on source erase or expiry. Keep only chain evidence. No new row for hash-only input. |
| `notes.sealed`, `feedback`, decision events | Include both plain JSON and sealed note bodies, salt, review and rating notes, held drafts and proposed arguments from both sources. A verdict leaves the body in storage today. Clear body and salt at note or source erasure or its own cutoff. Keep checked ids, codes, commitments and erasure metadata. Exercise rating replacements, expected answers, downstream labels and CDS feedback codes. Never retain CDS comments. |
| `written_items.body`, `written_rounds.header/ledger/report`, `written_assignments.grades` | Open the text and context together. Verify close, interruption in `closing`, expiry, item or source erasure and concurrent grading. Clear bodies, block access by old assignments. Keep validated rubric definitions, grade commitments, grades, counts and ledger ids under their own authorization. Check all names, scale labels, cases and report fields. |
| `store_datasets.data/report`, `store_proposals.case_id` | Inspect raw JSON Lines and sealed upload and improvement variants including case ids, input, labels, attributes and provenance. Uploaded data can be clear outside encrypt. Improvement copies include source ids and inputs. Disable and erase affected body versions on source deletion or expiry, retire dependent proposals, and check old job reads. Never put copied cases in agent files. |
| `eval_reports.dataset/report/ledger`, `store_jobs.target/dataset/config/lines/latencies/header/claim/error` | Parse reports, JSON Lines, headers, subgroup values, model/error fields, paths and partial results. Keep only permitted measures, labels, commitments and opaque case references. A length limit on a subgroup value does not make it safe. Remove any case-bearing intermediate and fence in-progress and resumed slices. |
| `store_upload_parts.data`, `store_uploads`, `store_files.data`, `store_versions.files/copied_from/validation/checks/pulled`, `hub_archives.data`, `hub_versions.metadata` | Include incomplete parts, rejected and orphaned uploads, decompressed filenames and bytes, manifests, examples, cards, validation output, model settings and scratch trees. Enforce the synthetic-only rule. A detector is insufficient proof. Stage privately with bounded expiry and cleanup on refusal. Check part completion and abandonment, purge of true orphans, the existing 30-day withdrawn-file rule and separate archive deletion. Quarantine contamination before serving or immutable publication. |
| `automation_holds.reason`, both approvals' `reference`, `registry_approvals.registry`, `store_promotions.reference/note/authors/reports`, `agent_connections.endpoint/allowed_origin/token`, `store_pins`, `store_keys` | Exercise unrestricted reasons, minutes references, origins, endpoint paths, key names and promotion notes. Restrict new permanent values to structured metadata. Route optional prose to a separately erasable body. The connection secret is a distinct sealed credential, cleared on reset or endpoint replacement, never returned as text. |
| `audit_events.payload/decision_id`, `hub_events.payload/subject` | Enumerate all pinned kinds and nested keys, including holds, break-glass, key and client names, reasons, withdraw/revoke operations, notice actors, governance, review, attribution, release and receipt fields. Include fields copied into decisions and inspection views. Preserve old signed bytes. Report any historic free text as retained and restricted. Never satisfy erasure by filtering a display. |
| `users`, `organizations`, `memberships`, `invitations`, `access_requests`, `api_keys`, `oauth_clients`, `oauth_tokens` and all actor fields | Treat issuer, subject, email, pending address, names, role lists, JWK fields, scope, preset, requester, reviewer, reporter and operator attribution as sensitive identity data. Retain needed history and revocations. Expire credentials and deny removed identities. Forbid case content in names and arbitrary claims. Separate identity disposition from case erasure. |
| `smart_sessions.data` by kind | Exercise cookie-sealed `pending`, `session` and `member`, clear `user` and `oidc-pending` claims, names, redirect targets and verifier, launch context, EHR token and patient identifiers. On migration invalidate unassignable sessions. Take once or expire, end on logout or revocation as applicable and sweep even without new puts. Keep `jti` and `cds-jti` replay digests until expiry, including across logout. Never store raw claims in diagnostic output. |
| `hub_claims.note`, `hub_namespaces.display_name`, `hub_reviews.note`, `hub_deletions.reason`, `hub_key_revocations.reason`, `hub_yanks.record`, `hub_acceptances.record`, `hub_evaluations.body` | Check every account, reason, reviewer field, signed statement, agent/configuration name, public dataset reference and evaluation. A signed payload cannot be edited. Use closed codes or reject free text before signing. Historical violations require explicit restricted disposition. Keep required withdrawal evidence after archive removal. |
| `hub_sites.name/note`, `hub_site_reports.body`, `hub_tickets`, corrections, nonces, publisher tokens, usage and all public key tables | Validate configuration, signature, actor, counts, consent, keyed commitments and every scalar id. Share only the defined counts and public metadata. Keep private evidence scoped, purge expired replay nonces at the protocol boundary and retain denial history. No raw cases in signed content. |
| `alert_deliveries.body/last_error`, `system_runs.detail`, `deployments.providers`, `settings.value`, `hub_meta.value`, usage, limits and monitoring | Decode all alert formats and retry copies, key/value prefixes, provider metadata, bucket names, counts and job detail. No case text, addresses in public output, secrets or exception strings. Respect independent operational expiry. Include proposed key references and recovery metadata. |
| Both stores' retry, checkpoint and log tables | Inspect route, principal, ids, claims, digests, part ids, statement, head notes, introductions, leaf streams, walk bytes and MACs. Keep no replay body. Expire retry state after its protected window. Keep durable spending evidence separate. Preserve log commitments and public verification keys. Never add plaintext or caller salts to an archive. |

Inventory non-table destinations as well. Include Python representations,
exception chains, database statement and parameter logs, pooler logs,
traces, metrics, security events, webhooks, caches, scratch directories,
worker messages, temporary indexes, exports, API and FHIR responses, browser
storage, client receipts, agent and model calls, grading files, evaluation
artifacts, registries, backups, SQLite journals and WAL, Postgres WAL,
replicas, point-in-time branches and the independent recovery journal.
For each, specify the system that can delete it and when. External holders
and immutable media need separate disposition. A logical row scan cannot
establish physical removal.

## 5. Prove retention through every copy

1. Instrument the real write boundaries alongside `tests/support/writer_pin.py`.
   Include `Session.commit_with`, direct statements, migration code, file and
   archive writes. Exercise each format variant, including the contents
   opaque to the pin. Parse bounded JSON, dynamic keys, JSON Lines, base64,
   escaped Unicode, compressed entries and credential-sealed rows using synthetic
   openers. Treat malformed, skipped or unreadable content as a failure of
   coverage unless independently proven destroyed. Add an unexpected JSON
   path, a blob, a late job write and a hidden child to prove detection.
2. Use distinct markers per source, field and owner. For each permitted
   sink first see the marker with the correct reader, then prove denial to
   the wrong one. For forbidden sinks require rejection or omission before
   persistence. Include valid-looking identifiers, metadata, nested values,
   normalized text and truncation. Record counts and locations only. Check
   the canary scanner against deliberately leaked and intentionally retained
   controls. Keep the second owner and unrelated content readable.
3. Cross `off`, `hash`, `encrypt`, agent full or hash, legacy mode changes,
   pending and resolved review, released and withheld actions, closed and
   open rounds, written and absent evidence, live and expired retries.
   Test one-note erase, decision erase, close, timed purge just before, at
   and after the fixed cutoff, repeated deletion and a multi-page backlog.
   Include both command and scheduler, API, library and export paths. Check
   that the original source cutoff still applies to a newer note or copy
   where it carries the source text.
4. Persist owner-scoped source links before any derivative becomes visible.
   Backfill old improvement records by opening the sealed JSON Lines and
   verifying provenance and case ids against the same owner. For opaque or
   unverifiable lineage quarantine the entire body version and dependent
   work. Today `_decisions.chain_input_reads` checks the decision id and
   owner. The decision row survives erasure, so checking its existence
   cannot authorize reading the copy. Recheck the source's live body and
   the denial ledger before materialization, before sending it to a provider
   and at the write that publishes a result. Verify an affected
   historical report still commits to the original dataset even while
   rerunning it is blocked.
5. Inject crashes around denial, each page, event commit and final evidence.
   Race reads, exports, review, grading, upload completion, copy creation,
   key retirement and a worker holding an old lease. Prove no disclosure
   after acknowledged denial and no resurrection after retry. A large
   fan-out may require a versioned asynchronous contract. Never acknowledge
   a complete erase before its promised work finishes.
6. Reopen with a fresh process. Scan all accessible rows as an independent
   inspector, open every surviving seal, load jobs and drafts, repeat the
   actual reads and exports and run full chain, note and log verification.
   Repeat against a pre-erasure backup, isolated until independent denials
   are applied. Repeat after a second recovery. Check no erased case is
   accessible even with restored old key metadata. Retain separate counts
   of outstanding media, recipient copies and immutable legacy exceptions.
7. Extend `tests/test_phi.py`, `tests/test_notes.py`, `tests/test_held_texts.py`,
   `tests/test_written_store.py`, `tests/test_store_jobs.py`,
   `tests/test_log_erasure.py`, `tests/test_telemetry_canary.py`,
   `tests/test_telemetry_contract.py` and `tests/test_openapi_contract.py`.
   Keep required spans and measurements present. Confirm withheld case
   data never appears in ordinary responses, diagnostics, intermediary
   tools or key-provider failures. Add type-check fixtures that reject
   direct logging, serialization, formatting or misrouting of protected
   text and permit a single audited adapter per use.

Exit with zero unclassified columns or variants, zero unexercised required
paths, zero unexpected markers and no unresolved copy in any claimed
erasure scope. A planned restoration control is insufficient. Keep the
affected claim open until recovery can enforce it.

## 6. Seed, measure, improve, repeat

### Reproducible inputs

Build a separate synthetic harness under `tests/support/` and a thin command
under `scripts/`. Proposed invocation after implementation, using only
explicit disposable targets provisioned by the test harness, is

```sh
uv run python scripts/bench_data.py --profile engine --events 1000000 --seed 41 --backend sqlite
uv run python scripts/bench_data.py --profile registry --events 10000000 --seed 41 --backend postgres
```

Require the harness to refuse inherited deployment URLs, credentials,
an existing target, ambiguous port ownership and external egress. Use the
same pinned database and pooler as CI. Dispose only of resources the run
created. Store a versioned recipe, a manifest, aggregate measurements and
small failing seeds. Never commit databases, secrets or large exports.

- Define size as **committed chain rows at the starting cut**, counted
  directly. Neither maximum sequence, decisions, log leaves nor total rows
  across the two stores is the denominator. Build separate engine and
  registry fixtures at exactly 1,000,000 and 10,000,000 each, then a mounted
  mixed run with both present. Measure on file-backed SQLite and direct
  Postgres. Exercise Postgres request paths through transaction pooling too.
  Use 10,000 events for development only.
- Start with seeds 41 and 4101. Pin simulated UTC time, timezone, engine
  and fixture digests, clock and draw streams, ids and test-only nonces,
  producer versions, payload sizes, owner assignments, event mix and
  interleaving. Seed only the isolated generator. `core/ids.seeded` does
  not control all credentials, timestamps or registry randomness. Use
  explicit synthetic adapters like `tests/test_registry_rows.py`. Separate
  deterministic seed time from real elapsed measurement time.
- Use 64 organizations with 80% of decision traffic in one, 10% in a second
  and the remainder distributed deterministically over 61 more, including
  a tiny owner. Reserve the last owner for empty results. Include an agent
  filter with zero hits and one with many hits, timestamp ties and all
  priorities. Also run a high-cardinality control
  with 4,096 streams. Specify the active and recalled versions per stream.
- Target at least 35% decision creation events in the engine. Of decisions,
  leave 20% pending, resolve 20%, include AUTO, ABSTAIN and BLOCK, link
  10% in valid runs including shadow and version changes, and put feedback,
  actions, starts, receipts, review notes and drafts on overlapping subsets.
  Include multiple actions and notes, withheld outputs, approvals, a
  deployment hold and local holds with legal intervening decisions.
  Use an encrypted primary fixture with 1 KiB typical inputs, 8 KiB for
  every twentieth and 64 KiB for every thousandth. Add separate bound-size
  cases. Include jobs, datasets, written rounds, copies, retries, stale
  claims, expiry ties, rotated keys, log introductions and signed checkpoints.
- Make exactly 10% of the starting engine event count in **expired source
  input rows** for the retention trial. Record additional expired notes,
  written items, copies, parts and reservations separately. Keep non-expired
  controls. Seed the registry through real namespace, site, key, review,
  publish, withdrawal, deletion, signed count and evaluation transitions.
  Start with 64 namespaces, half listed, 128 reporting sites across owners
  and 256 distinct signed synthetic archives, including identical member
  files in two namespaces. Include both retained and deleted versions. Generate
  repeatable history from legal review, key, token, ticket and correction
  operations within their caps. Advance simulated time to satisfy expiry
  and quota rules. Pin archive count, compressed and expanded bytes, versions,
  hidden entries, claim states, tickets and withdrawals beside the recipe.
- Count events emitted per complete operation. Plan the tail with legal
  single-event operations. Never truncate a transaction or pad a load with
  unrelated notices. `scripts/bench_log.py:_fill` measures a one-stream
  notice history. It is useful as a control. It cannot supply this fixture.
  Prefer genuine writers. Any bulk builder must first reproduce the public
  writer's small fixture byte for byte, including ordered commits, then pass
  independent counts, both chain verifiers, stop order, row checks, log
  integration, signed export checks, query results and sample decryptions.
- Rebuild twice and compare the manifest and hashes in each backend. Record
  any intentional differences in backend representation. Keep exact counts,
  head, digest and deterministic query and deletion expectations per cut.
  Clone a verified, quiescent starting snapshot for **each** destructive
  trial and paired run. Keep seeding, index construction, statistics
  collection and cache preparation times separate and report them.

### Measurements and gates

Use the [ADR budgets](../../docs/decisions/ADR-0041-organization-data-and-scale.md#proposed-acceptance-budgets)
as proposed absolute limits. Qualify a dedicated runner first. A candidate
has 8 dedicated CPU cores, 32 GiB RAM, local SSD, no swap, fixed database
and application memory limits and a controlled network-delay proxy.
Preflight space for seeds, clones, indexes, spool, rollback image and
measured WAL growth with 25% headroom. Pin machine, OS, filesystem, Python,
Node, Postgres, pooler, storage settings, worker count, build and dependency
digests. Publish the profile before qualifying either size. Never extrapolate
a pass from a smaller run or a different host.

| Path | Exercise | Check separately |
|---|---|---|
| Full verification | `AuditStore.verify(notes=True)`, external checkpoint, stop findings, registry `verify`, integrity after purge, cold integrator, full Python and TypeScript export checks | Exact verified population, first bad sequence, evidence of omissions, time, peak RSS and scratch. Run checkpoint-tail verification as a separate measurement. |
| Queue | Hit the actual review route with the first 50, with and without agent filter, for hot, small and empty owners. Exercise both permitted input reads and metadata-only queries where supported. Check a deep page on the underlying query. | Exact order, feedback counts, actions, drafts, followers and audited reads. Include decryption and serialization. Compare plans with current ordering and candidate indexes. |
| Retention | Finish the entire fixed backlog from identical clones. Measure first, middle and last batches, empty sweep, interrupted resume and high fan-out. Include actual journal, log and summary costs when enabled. | Correct deletions and residuals, bytes, batches, lock times, no starvation of a hold, no skipped owner, verification after cleanup. Separate expired-key and orphan-archive cleanup. |
| Benchmark | Adapt `scripts/bench_chain.py` to start from the populated clone. Use the signed-in local synthetic provider, direct and pooled, 0, 1 and 5 ms, 1 and 8 callers, 1 and 2 processes. Include keyed, unkeyed, replay, linked, metered and heavy writes. Use an equivalent local HTTP control on SQLite. | Offered, admitted, completed and refused rates, decisions/s, p50, p95, p99, pool and lock waits and holds, cold and warm key costs, signed-head lag and unrelated-owner latency. Separate zero-delay results from distance effects. |

Measure cold starts in fresh processes, state the OS cache condition, warm
up identically, then alternate candidate and control for five measured
pairs per qualifying cell. Use at least 1,000 measured replies per latency
cell and a 60-second minimum window for steady load. Use nearest-rank
percentiles from raw timings measured from scheduled arrival, counting
timeouts, late arrivals, errors, dropped work and retries. Report sample
counts and all runs. Check absolute ceilings on every run and relative
budgets on paired medians. An unstable or incomplete comparison needs a
new quiet run. Preserve failed records.

For each size compare unmodified code against each change individually,
then the combined candidate against the starting commit on the same logical
data. Measure separately the cost of binding, forced policy, constraints,
head update, cryptography, cold manager delay, deletion journal and indexes.
Keep the existing empty-store baseline intact. A predecessor that runs out
of memory supplies a failed control, never an infinite allowance. Require
absolute limits and repeat against the first viable version for regression.

Measure elapsed monotonic time and OS peak resident memory of the full
measured process tree, including children and native allocations. Enforce
the ADR's per-serving-process cap and record the aggregate separately.
Use isolated resource groups or equivalent peak counters. Record database
and pooler peaks and I/O separately. Track index and data bytes, spill,
dead rows, write amplification, WAL or SQLite side files, snapshot age,
connections, statement counts, lock share, key-service requests, signed
head coverage, recovery suffix size, traffic and cost. A language allocator
counter alone misses native memory. Bound and clean encrypted scratch and
all temporary state on failure. Refuse missing samples.

### Soak and interruption

Proposed gate at **both** initial sizes on each supported serving path.
Run six continuous hours after a 15-minute warmup, then a 24-hour
pre-release run at ten million on the intended deployment profile.
Record the actual size every interval as work accumulates. Use fresh
clones for the fixed-size assertions. Do not delete live audit history to
hold a target size.

- Establish sustainable capacity on the populated control for the same
  mix. Offer a seeded open-loop stream at 60% of that measured capacity.
  Of 100 requests, send 60 decisions, 15 queue reads, 10 review or
  feedback writes, 5 retry or action calls, 5 receipt or proof reads and
  5 registry reads or writes. Use valid prerequisites, maintain an
  independent witness of ids and effects and refuse an incomplete fixture
  before timing. Count every scheduled request. Fix limits, budgets and
  simulated provider capacity for this load, measuring admission overhead
  with quotas on. Report intentional limit tests separately.
  Keep a steady trickle for a small owner beside the hot one.
- Run integration continually, a retention slice every five minutes and
  checkpoint, verification and rotation at recorded offsets, including
  overlap. Test interrupted rotation, stalled row, a dropped commit reply,
  cache expiry, a temporary manager outage and signer restart in marked
  fault windows. Cover an entire verification and retention run under load.
  Measure the regular path with and without these jobs. Keep long-running
  verification outside a hosted request with a shorter deadline.
- Every hour offer twice measured capacity for 60 seconds, including a hot
  owner at twice its share. Preserve the `tests/support/load_job.py` overload
  contract, including 503 retry advice within 100 ms with at most one
  refusal per thousand up to 250 ms, and p99 below 500 ms for liveness,
  queue and hold. Keep the small owner's refusals at zero and compare its
  p99 alone, beside the hot owner and with the stalled row. Report the
  known E3 isolation gap separately, including its proposed 20% margin.
  Do not claim it closed by an aggregate percentile.
- Sample every minute and evaluate five-minute windows. Require no lost
  acknowledged decisions, unexplained duplicates, cross-owner reads, late
  releases, exposed markers, silent failed jobs or missed required signals.
  Under steady load require all scheduled work accounted for and at least
  99.9% successful valid requests. Keep refusal, deadline and fault windows
  in the report with their own expected outcomes. After a fault, require
  the new backlog to drain within the next five minutes and zero leaked
  connections or abandoned leases after the configured expiry and drain.
- Keep memory, request and lock caps throughout. Run the full timed
  maintenance checks against a snapshot taken at each required size while
  the live store grows. Record later cuts at their actual size separately.
  Budget disk and verification work using the measured event rate, including
  queue-read events, and preflight a complete soak before reserving a runner.
  After warmup, the median RSS of the last 30 steady minutes may exceed
  the first 30 by at most 10% plus 16 MiB
  per serving process. Report restart peaks separately and require an
  uninterrupted interval to assess growth. Require stable descriptors,
  bounded scratch and queues, timely cleanup and enough disk for the next
  maintenance cycle. Finish by draining, verifying both chains and exports,
  reopening the stores and comparing all committed work to the witness.

### Where to optimize first

Measure before changing storage. Inspect cold and warm plans, actual rows
read, sorting and spills for `_decisions.query`, feedback subqueries,
`_followed_by`, `_retention` and `_rotation`. Test the exact CASE priority
order with an owner and status prefix, creation time and id. Include
`GET /api/review?limit=50`, its default 100, the 500 cap and the summary.
A reader can add one `input.read` per revealed decision. Count that write
amplification. For verification bound the maps in `_verify`, `StopOrder`,
`RegistryStore.verify` and the log walk, including high-cardinality streams
and large archives. For each proposed index or temporary store publish its
write, migration, maintenance, disk and recovery cost and the read benefit.

Compare against `tests/baselines/round_trips.json`, the lock statement,
parameter, byte and row ratchets, `tests/test_connection_budget.py`,
`tests/test_round_trips.py`, `tests/test_lock_tables.py`,
`tests/test_lock_ratchet.py`, `scripts/bench_chain.py` and
`scripts/bench_log.py`. At defaults the process budget is 11 for one store,
21 for both, and the site budget including a command and backup is 23.
Count direct and pooled connections, including any new control identity.
Do not hide an extra round trip in authentication or reset. The existing
1 MiB ordinary write limit and its named bounded exceptions still apply.

## 7. Order of delivery and evidence to publish

| Stage | Can start when | Required exit |
|---|---|---|
| 0. Catalog and witnesses | Design reviewed | Current-mark tests and explicit gap report. Add the small generator separately. |
| 1. Independent trials | Stage 0 | Stock Postgres binding and SQLite feasibility, real roles and pool reuse, head and constraint costs, key-provider fault tests, baseline seed manifests and resource profiles. No production migration. |
| 2. Reader bridge | Current contracts and predecessor identified | Old row digests verified through exact projections. Content and key readers distinguish historical versions. Accepted upgrade and recovery path or a documented forward-only boundary. |
| 3. Ownership and constraints | Trials A–C passed on both stores | Catalog parity, ownership proof, validated rows, forced policies, bounded connection model and writer fence. Keep activation isolated if key and deletion protections are incomplete. |
| 4. Managed keys and text | Custody selected, owners verified, independent denials available | Reader-first transition, lineage, type checks, rotation and erasure matrix, restoration without resurrection. No raw keys in the protected runtime environment. |
| 5. Scale and soak | Baseline measured early, rerun after each stage | All cells and paired budgets measured for the candidate, planted failures caught and full evidence published. No passing by omission. |
| 6. Acceptance | Independent design and implementation reviews, integration and recovery drills complete | Record exact versions, evidence and remaining gaps. Close each standard row only for its proven scope. Release remains the owner's decision. |

Keep a small deterministic CI gate on every change and a separate large
run on a dedicated machine with fixed limits. Make the judge fail on
missing sizes, seeds, paths, operations, samples, peak memory, clocks,
wrong counts, stale build digest or incomplete soak. Unit-test the judge
with deliberately failing reports. Archive counts, hashes, profiles, command
lines without secrets, per-run timings, failures, reruns, CI minutes, cost
and flaky tests. Include the unchanged demo evaluation of 326 automated
out of 600 as a required check, plus the full SQLite and Postgres suites,
browser suite, simulation, older releases and both log verifiers. A published
development number does not close a release gate.

Operator decisions still needed are the custody and restore model, acceptable
retention and legacy dispositions, the supported SQLite trust profile, the
qualified hardware and funded run cadence. Engineering trials decide which
binding works, the key and cache limits, how to fence a remote signer,
which indexes pay for themselves and whether a proposed ceiling is
attainable. No live resource is required for stage 0. Hosted evidence,
external retention, credentials and irreversible deletion require separate
authorization.

When integrating the proposal into the documentation site, add ADR-0041
once under Decisions in `mkdocs.yml`. Verify with
`tests/test_packaging.py` and a strict MkDocs build. Keep the plan in
`notes/` outside the published site.

## Appendix. Starting column inventory

This is a checklist for the first test, transcribed from the actual /5 and
/4 catalogs and their pins. Each column has one **first check** below, in
addition to the scope in section 1 and disposition in section 4. The choice
of check is a design proposal. It makes no assertion that historical values
already pass. A dash means no field of that class. Field names within a cell
are separated by spaces.

- **Inspect content** (91 columns) by decoding each permitted variant,
  including free text, references, opaque data, credentials, nested
  documents and files. Match recipients, copies, deadlines and erasure.
- **Restrict identity or access** (126) to the named authority and lifecycle.
  Reject case text even in a legitimate identity field. Check credential
  material, verification data, machine and person identifiers and claims.
- **Validate scalars** (292) against a closed vocabulary, original trusted
  declaration, generated-id rule, timestamp grammar or commitment format.
  Include checks for arbitrary text inside a valid-looking label or subject.
  Unproven values move to content review and block acceptance.
- **Check numeric type** (83) and domain in the stored row. A declared
  numeric affinity alone cannot exclude a text marker on SQLite.

These cover 496 text, 13 binary and 83 numeric columns in the shared
catalog. The same `rate_limits` fields occur in each isolated store.
Compare the complete set of table and column pairs, their types, duplicates
and missing entries. Follow references across classes. For instance,
`notes.sealed` needs a content check and an erasure check even though the
note id left in the chain passes a scalar check.

### Engine and the shared limiter

| Table | Inspect content | Restrict identity or access | Validate scalars | Check numeric type |
|---|---|---|---|---|
| `access_requests` | — | `user_id org handled_by` | `id created_at handled_at outcome` | — |
| `agent_connections` | `endpoint token allowed_origin` | `org token_set_by changed_by allowed_by` | `id agent_id token_set_at changed_at allowed_at` | — |
| `alert_deliveries` | `body last_error` | `org` | `id created_at updated_at event status next_attempt_at` | `attempts last_status` |
| `api_keys` | `name scopes` | `id key_sha256 org created_by revoked_by replaced_by` | `role created_at revoked_at expires_at preset` | — |
| `audit_checkpoints` | — | — | `hash created_at` | `seq` |
| `audit_events` | `payload` | — | `decision_id event created_at prev_hash hash` | `seq writer` |
| `automation_holds` | `reason` | `org set_by lifted_by` | `id agent_id agent_digest set_at lifted_at` | — |
| `capability_versions` | — | — | `environment version since` | — |
| `checkpoint_statements` | `statement` | — | `day` | `seq` |
| `decision_inputs` | `ciphertext details` | — | `decision_id created_at` | — |
| `decisions` | `record after_ids` | `reviewer org` | `id created_at agent_id agent_version outcome recommendation priority review_status final_label resolved_at observed_label workflow_run_id agent_digest held_from` | `confidence latency_ms cost_usd human_override refused provider_errors` |
| `deployments` | `providers` | — | `id environment release agent_id agent_version agent_digest started_at` | — |
| `eval_reports` | `dataset report ledger` | `org` | `id created_at agent_id` | — |
| `feedback` | — | `reporter` | `id decision_id created_at agent_id rating expected_question expected_label superseded_by` | — |
| `governance_approvals` | `reference` | `org approver revoked_by` | `id agent_id agent_digest created_at expires_at revoked_at` | `risk_level` |
| `idempotency_keys` | `ids` | `org principal key_hash fingerprint claim` | `route state result_kind` | `generation lease_until parts status created_at expires_at` |
| `idempotency_parts` | — | `org principal key_hash` | `id state` | `part` |
| `invitations` | `roles` | `token_sha256 org email created_by accepted_by revoked_by` | `id created_at expires_at accepted_at revoked_at` | — |
| `log_heads` | `note` | — | `root` | `size time` |
| `log_leaves` | `introduction` | `org` | `nonce` | `leaf seq org_prev org_n` |
| `log_tiles` | — | — | `hashes` | `level idx width` |
| `log_walked` | `walk` | — | `mac` | `one` |
| `memberships` | `roles` | `id org user_id pending_email created_by removed_by` | `created_at removed_at` | — |
| `monitor_days` | — | `org claimed_by` | `day claimed_at done_at` | — |
| `notes` | `sealed` | `org erased_by` | `id decision_id event created_at erased_at` | — |
| `oauth_clients` | `name scopes jwks` | `client_id org created_by revoked_by` | `role created_at revoked_at keys_replaced_at` | `keys_version` |
| `oauth_tokens` | — | `token_sha256 client_id scope` | — | `expires_at keys_version` |
| `org_usage` | — | `org` | `day metric` | `count` |
| `organizations` | `name` | `id created_by` | `created_at` | — |
| `principal_usage` | — | `principal` | `day` | `count` |
| `provider_usage` | — | — | `day provider` | `calls` |
| `rate_limits` | — | `bucket` | — | `tat expires_at` |
| `registry_approvals` | `registry reference` | `org approver revoked_by` | `id agent_id agent_digest created_at revoked_at` | — |
| `settings` | `value` | — | `name` | — |
| `smart_sessions` | `data` | `key_sha256` | `kind` | `expires_at` |
| `store_datasets` | `name data report` | `org created_by` | `id agent_id digest sha256 kind created_at state` | `cases sealed size` |
| `store_files` | `data` | — | `sha256` | `size` |
| `store_jobs` | `target dataset config lines latencies header error` | `org claim created_by` | `id dataset_sha256 state claimed_until report_id created_at finished_at` | `dataset_cases done total` |
| `store_keys` | `public_pem` | `org added_by` | `id key_id added_at revoked_at` | — |
| `store_pins` | `registry name value` | `org pinned_by` | `pinned_at` | — |
| `store_promotions` | `authors reports reference note` | `org approver retired_by` | `id agent_id digest version version_id created_at retired_at` | `automate` |
| `store_proposals` | — | `org case_id decided_by` | `id digest dataset_id state decided_at` | — |
| `store_upload_parts` | `data` | — | `upload_id` | `n` |
| `store_uploads` | — | `org created_by` | `id sha256 created_at` | `size` |
| `store_usage` | — | `org` | `day` | `uploads bytes jobs datasets` |
| `store_versions` | `files copied_from validation checks pulled` | `org created_by` | `id digest agent_id version parent_digest source created_at state state_at` | — |
| `system_runs` | `detail` | — | `job ran_at outcome` | — |
| `usage_ledger` | — | `org` | `day provider_type purpose` | `calls priced_calls input_tokens output_tokens cost_usd` |
| `users` | — | `id issuer subject email name` | `created_at last_sign_in_at` | — |
| `written_assignments` | `grades` | `org user_id membership_id` | `id round_id item_id created_at ended_at graded_at` | — |
| `written_items` | `body` | `org` | `id round_id item created_at erased_at` | `sealed` |
| `written_rounds` | `header ledger report` | `org created_by` | `id agent_id agent_digest rubric rubric_sha256 state created_at closed_at` | — |

### Registry additions

| Table | Inspect content | Restrict identity or access | Validate scalars | Check numeric type |
|---|---|---|---|---|
| `hub_acceptances` | `record` | — | `namespace name version created_at` | — |
| `hub_archives` | `data` | — | `archive_sha256` | — |
| `hub_claims` | `note` | `org claimed_by decided_by` | `namespace created_at status decided_at` | — |
| `hub_deletions` | `reason` | `deleted_by` | `namespace name version created_at` | — |
| `hub_evaluations` | `configuration dataset body` | — | `id namespace name version status rerun key_id created_at` | — |
| `hub_events` | `payload` | — | `subject event created_at prev_hash hash` | `seq writer` |
| `hub_idempotency` | `ids` | `org principal key_hash fingerprint claim` | `route state result_kind` | `generation lease_until parts status created_at expires_at` |
| `hub_idempotency_parts` | — | `org principal key_hash` | `id state` | `part` |
| `hub_key_revocations` | `reason` | `revoked_by` | `key_id namespace created_at` | — |
| `hub_keys` | `public_pem` | — | `key_id namespace created_at` | — |
| `hub_log_heads` | `note` | — | `root` | `size time` |
| `hub_log_leaves` | `introduction` | `org` | `nonce` | `leaf seq org_prev org_n` |
| `hub_log_tiles` | — | — | `hashes` | `level idx width` |
| `hub_log_walked` | `walk` | — | `mac` | `one` |
| `hub_meta` | `value` | — | `key` | — |
| `hub_namespaces` | `display_name` | — | `name publisher_type created_at` | — |
| `hub_publisher_tokens` | `name` | `id token_sha256 org owner revoked_by` | `namespace created_at expires_at revoked_at` | — |
| `hub_reviews` | `note` | `reviewer` | `id namespace name version digest created_at` | `risk_level ordinal` |
| `hub_site_keys` | `public_pem` | `added_by revoked_by` | `key_id site created_at revoked_at` | `compromised` |
| `hub_site_nonces` | — | — | `site nonce created_at` | — |
| `hub_site_reports` | `configuration body` | — | `id site key_id ticket namespace name version digest body_sha256 created_at supersedes` | — |
| `hub_sites` | `name note` | `id org created_by decided_by closed_by` | `status created_at decided_at closed_at` | — |
| `hub_ticket_corrections` | — | — | `ticket supersedes created_at` | — |
| `hub_tickets` | `configuration` | `submit_sha256` | `id site key_id namespace name version digest commitment nonce created_at expires_at status` | `remote_consent n` |
| `hub_token_use` | — | `token_id` | `last_used_day` | — |
| `hub_versions` | `metadata` | — | `namespace name version created_at archive_sha256` | — |
| `hub_yanks` | `record` | — | `namespace name version created_at` | — |
