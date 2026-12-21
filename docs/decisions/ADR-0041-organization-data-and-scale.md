# ADR-0041. Organization data and scale

## Status

Proposed on 2026-12-12 for wave E7. Mendari remains in research preview.
This record authorizes no rollout, change of retention, destruction of a key
or change of what an agent may automate. The build plan and the inventory by
table are in `notes/plans/e7-organization-data-and-scale.md`.

The baseline is `fe4493bf`, engine `mendari-engine/5` and registry
`mendari-registry/4`. The local release `v0.5.0` (`99732607`) writes engine
`/5` and registry `/3`. ADR-0040 at `ab3aa242` is a **proposal** for E6.
Neither its layout protocol, its prospective writer numbers nor its recovery
service is assumed here. See the proposed record with
`git show ab3aa242:docs/decisions/ADR-0040-replay-upgrades-and-recovery.md`.

## Decision

Three rows of the [engineering standard](../engineering-standard.md) need
different evidence. Keep all three open until their checks run on the versions
and deployment forms they cover.

| Row | Required result | A counterexample |
|---|---|---|
| 10 | The database limits each transaction to its authority and rejects a specified set of invalid rows. A manager protects distinct organization keys. No secret key material reaches the environment. | An unfiltered read returns a foreign row, a stale writer seals after a key change, or an installer writes a signing seed into the process environment. |
| 11 | Account for every place text can go. Remove each erasable copy and prove the remainder contains no case text. Keep the existing signal and disclosure checks. | A copied case can still run as a proposed test after the source was erased. |
| 14 | Full verification, the review queue, retention and the decision benchmark fit explicit time and memory limits at one and ten million events and during a soak. | A fast verification skips notes, a small organization waits behind a large one, or memory grows with every page. |

**Start with evidence only.** Freeze the current catalog and exercise the two
counterexamples below. Follow with a small seeded run. No DDL in the product,
new key, writer mark, changed pin or changed release contract is needed for
that work. A failing protection is a recorded gap until the implementation
makes its negative test pass.

### What the current code establishes

- The engine and registry can share a database. Fresh SQLite catalogs and the
  two writer pins agree on 52 and 28 tables respectively. Only 31 and 6 have a
  column named `org`. There are 79 tables together because both define
  `rate_limits`. An organization's own key is `organizations.id`. In
  `hub_log_leaves`, `org` is a log stream, usually a **namespace**. Counting
  column names would miss both cases.
- A synthetic namespace claim verified in the current registry. Adding one
  nullable `org` column to `hub_namespaces` in a disposable SQLite copy made
  verification report a changed namespace, with no row updated. The registry
  hashes whole rows. Even an additive layout can change a signed history's
  interpretation. Projecting only the original columns reproduced the
  committed digest. Changing an original field still failed the comparison.
- In a synthetic encrypted SQLite store, two reviewed decisions became one
  improvement dataset. Erasing one decision and purging the other left zero
  source inputs and zero live notes. Both inputs still opened from the dataset.
  `verify(notes=True)` passed. Chain integrity and erasure are separate tests.
- [ADR-0038](ADR-0038-one-statement-under-the-chains-lock.md), trial T5, found
  that a policy-filtered head read saw sequence 3,003 when the shared chain
  was at 3,006. Its small non-owner trial kept the opening and write to one
  round trip each. It used five tables and a test role switch. Repeat it on
  the actual stores, login roles and workload before estimating the cost.

## 1. The database boundary

### Give each operation one authority

At the boundary between authentication and the store, make an immutable scope
with deployment, store, purpose, authenticated principal, allowed operation and
where applicable an owner, namespace or site. Pass it to the backend at **every**
entry, including library and command-line calls. Bind it before the first
lookup in that scope. A request header can check the selected organization.
It cannot select a different one. Keep permission checks and explicit SQL
predicates as independent checks.

| Operation | Authority and limits |
|---|---|
| Ordinary engine work | Exactly one validated organization. Resolve claims, membership, machine scopes, SMART registration or CDS client by the existing rules. Recheck active membership and revocation on fresh requests, including a retry. Bind a job, its slices, caches, uploads, streamed pages and follow-up work to the same owner. Reject mismatched explicit arguments before work. |
| Sign-in and personal work | A separate, narrowly callable resolver can look up a presented token digest, client, session or verified identity and return only the facts required to authenticate. A person without a selected membership may choose their own membership, accept an invitation or request access. No ordinary organization query is possible. Bind pending memberships only for that verified identity. Preserve one-use claims, invitation checks and the first-administrator latch. |
| Open mode and tools | An explicitly configured single-organization sandbox acts for `default`. Refuse to serve it over a multi-organization database. An ordinary tool names its organization. A whole-store operation names a separate authority and purpose. The current `tenancy.current() is None` convention cannot authorize all rows. Preserve `acting_for_nobody` as a denial. |
| Operator and maintenance | `operate` keeps [ADR-0022](ADR-0022-the-first-administrator-and-the-operator-organization.md)'s limited results. A web administrator cannot take a database role. A scheduler enumerates owner ids through a bounded control operation and opens a new scope per owner for retention, monitoring, delivery and rotation. A global hold, ending sessions, bootstrap, backup, recovery, verification, integration and export have separate, audited purposes. |
| Registry | Apply the same restrictions standalone and mounted. A publisher token authenticates one namespace and its owner. A session alone cannot publish. A registry reviewer acts under the review organization's permission, without self-approval. A site acts for its own signed request, independently of the agent's publisher. Make every public read through a restricted projection. |

The exceptional transactions that span owners need their own closed entry
points. For example, `bind_pending` can bind several memberships of one verified
person atomically. It must never accept an arbitrary list of organizations.
Cross-organization reports and verification return authorized counts and
findings only. A full verifier must prove it has the entire snapshot before
reporting success. A tenant scan of an empty view cannot pass for verification.

### Postgres roles and connections

Use a non-login schema owner. A separately provisioned, direct migrator can
assume it only during a named migration. The online engine, registry and jobs
hold no owner or migrator credential. They log in as non-owners without
superuser, `BYPASSRLS`, role administration, schema creation, replication or
membership allowing elevation. Grant only the required operations, columns,
sequence access and named functions. Revoke inherited and public defaults,
including function execution and schema creation. No request role may truncate,
replace a trigger, change a policy, read unrestricted views or select a
maintenance role. Use separate credentials for maintenance and recovery.
The pool name says what can wait there, never what a login may see.

Enable **and force** row-level security on every organization-bearing or mixed
table, including new tables, partitions accessible directly and staging rows.
Use explicit command and role policies. Check the old row with `USING` and the
proposed row with `WITH CHECK`. Require the same immutable owner, purpose
and parent scope. Deny missing, empty, expired, wrong-store and unknown scopes.
Never combine an unrestricted permissive policy with a tenant policy. Inspect
effective privileges, role inheritance, object owners, policy expressions and
function definitions in the catalog. Fail startup on drift. Keep the short
list of global relations in the plan under the same catalog test.

**A setting transports scope. It cannot grant it.** A shared application
login can set a custom variable. An equality against that variable alone
protects against a missing predicate but lets the login choose another owner.
Use the following protocol in the shared-pool trial.

1. A trusted authentication boundary issues a short-lived authorization for
   the exact scope above, bound to the database login, audience, authorization
   generation, request id and expiry. The query role cannot mint one. Never
   take this proof from an HTTP parameter. Derive the permitted namespace or
   owner from authenticated records, including the site's registration.
2. Send the proof as a parameter to a fixed binding function in the opening
   pipeline. Validate it with pinned verification material, reject invalid or
   stale authority and install a transaction-local binding using
   `set_config(..., ..., true)`. Bind the verified result to the backend and
   current transaction with an authenticator the caller cannot forge. A policy
   trusts only the checked binding for this transaction and role. Editing,
   clearing or replaying its settings must never widen visibility. Bind once.
   Do not mark scope evaluation immutable or cache it across executions.
3. Keep any `SECURITY DEFINER` function static and schema-qualified.
   Require a fixed trusted search path, no dynamic SQL, a non-login owner
   with minimum grants and explicit policies even for that owner. Limit the
   resolver, stop lookup, signing inputs and head operations separately.
   No secret or raw proof in
   SQL text, server logs, telemetry or errors. Resolve the proof once per
   statement where possible. Verify the actual plan on large scans.

At enrolment and during the catalog check assert both `relrowsecurity` and
`relforcerowsecurity` for each covered table, its precise commands, role
grants and predicates in `pg_policy`, and no path from an online login to
an owning or bypass role. Check views under their effective execution role.
A projection available to ordinary callers must filter under the invoker
or cross a deliberately restricted function boundary. Avoid revealing row
existence through global unique or referential checks. Where a key must
stay globally unique, allocate it internally or mediate the operation and
return the same public refusal as for an unavailable identifier.

Prove the verifier, transaction binding, read-only transaction support and
cost on the actual Postgres versions and poolers first. A control design uses
a fixed login per owner, a protected mapping from `session_user` and a matching
transaction-local owner. It needs bounded pools and preservation of the true
login through the pooler. Use it only where those conditions hold. If neither
design passes, leave the protected profile unavailable. Neither design defends
against a compromised authenticator, a database superuser or the host owner.

Cover both opening forms in `core/db.py`. The decision's
`_write.opening_read` currently travels as text with `BEGIN`. Convert it to a
parameterized pipeline preserving its stamps and single trip. Extend the
`Read` list pipeline too. Order the bounds and binding before the advisory
lock. Read the head and stops together in a READ COMMITTED statement
**after** the lock statement. Preserve REPEATABLE READ, READ ONLY snapshots.
A binding statement that fixes the snapshot must be part of the intended
cut. Cover ordinary reads, counter and atomic writes, unchained work
and direct reads too. Restrict ping, catalog and transaction-outcome
lookups to their own fixed queries.
Preserve the bounded check of a cut commit by transaction and backend id without
granting general backend termination to a request.

Retain the four independent pools, including the existing sign-in writes
through reader sessions. One process with defaults has 4 readers, 2 writers,
2 counters and 2 unchained connections per store, plus one shared allowance
for opening. Budget all roles within those limits or revise the deployment
budget with measurements before shipping. A direct URL is a transport choice.
Today `migrate_url or url` can perform setup. A protected runtime open only
validates. Provision even an empty protected database separately. Never give
the online process a second, privileged URL as a fallback.

Roll back on cancellation, timeout, failed binding or partial pipeline.
Discard a connection of uncertain state. No session-scoped setting, role switch
or pool reset is a security boundary. Rebind on every checkout, retry and new
transaction, even on the same backend. Preserve deadline, drain, watchdog,
commit-unknown and retry semantics of ADR-0029, ADR-0033 and ADR-0036.

### SQLite

SQLite has no server login or native forced row policy. Preserve local use
and test the same ownership and row invariants on **Mendari-managed
connections**. The file, its directory, WAL, temporary storage, backups and
the process are one trust boundary. Never certify arbitrary file access as
tenant isolation. A deployment needing an independent database principal for
each scope must use the verified Postgres profile.

Prototype connection-local scoped read views and an authorizer denying reads
of base tables except through those views or fixed internal operations. Provide
the validated scope through a connection-local function which fails closed
when unbound. Deny schema changes, attachment, extension loading and alternate
ways to read the file. Permit only reviewed write templates with database
triggers checking both old and new scope and the parent. Test upsert, delete,
`RETURNING`, row counts, cached statements and triggers explicitly. A filtered
read view alone cannot protect these writes. Enable and check foreign keys on
every handle before transactions, including pooled and in-memory handles.
Clear the binding and invalidate unsafe statement caches on return. Keep
`BEGIN IMMEDIATE` for exclusive writes and snapshot semantics for reads.
A connection that cannot enforce the contract fails closed. If the trial
fails, keep shared SQLite in the trusted local profile only and report that
gap. Do not silently split an existing chain among files.

### One head per store, one ordered append

Adopt ADR-0038's D4. Give each chain a protected head row keyed by store
(`chain_heads`), containing the last actual sequence, hash, timestamp and
event count. No payload or owner. Initialize from a verified, drained chain,
including gaps, with an explicit genesis for an empty one. Distinguish a
missing row from genesis. This is independent of E5's signed Merkle heads.

- `head_read` reads the row with database time under the existing lock.
  `keep_head` still caches the staged hash and timestamp inside the transaction.
  Read a covering deployment hold through a restricted projection, including
  under the lock. A tenant may see its effect without reading its reason or
  lifting it. An unreadable stop never means permission.
- Preserve the single ordered chain insert, guard counts, payload bytes,
  writer equality trigger and unique predecessor. Use an after-insert trigger
  over the actual inserted rows. On Postgres use a statement trigger with
  a transition table sorted by generated sequence. Use a row trigger on
  SQLite. Require the first predecessor to equal the locked head,
  each next predecessor to equal the previous hash, increasing sequence and
  valid nondecreasing timestamps. Compare and set exactly one head row to
  the last inserted values and add the actual count. Refuse divergence within
  the statement. A guard yielding no events leaves the head unchanged.
  Only this trigger can advance it. Exercise direct and migration appends too.
- Count trigger work and internal locks separately. No extra client statement
  under the lock, no network I/O there and no dependence on sibling write
  order. A guarded failure must leave the head, chain and business rows
  consistent. A fenced decision may still commit the usage it owes under
  ADR-0037. Full verification recomputes the head and checks it against
  independent checkpoints. The row alone proves no history.

Keep [ADR-0039](ADR-0039-the-log.md)'s separate origins, bridges, receipts,
stream selection and visibility. Owner columns are access metadata. Derive
them from authenticated parents and validate against the original payload
and event kind. Do not rewrite historical hashes or infer ownership from the
previous event. In particular, a site's version evidence belongs to the site,
even where the event's subject names another organization's agent. Preserve
the registry's private stream and its public publication and withdrawal proofs.
A public projection must prove listing positively. Hiding pending claims
with a policy and then treating a missing claim as listed would expose them.

### Rows the database must refuse

Maintain a versioned list of constraints and a legal neighbour for each
rejection. Enforce them on inserts **and** updates, including conflict paths.
Use explicit nullability, closed domains, conditional checks, unique indexes
and composite foreign keys. For example, give `decisions` a unique
`(org, id)` key and reference it from `decision_inputs(org, decision_id)`
and `notes(org, decision_id)` with both child columns required. A child
cannot name a real parent in another organization. Where a rule spans rows,
use a constrained write or validation that sees the final set. PostgreSQL sibling
writes in a data-modifying `WITH` must never depend on seeing each other by
rereading the target table. Prove parity with SQLite's sequential writes.
Never defer a critical refusal past the point where the client can establish
the outcome of its commit.

| Family | Minimum rejected cases |
|---|---|
| Owner and parent | Blank, malformed, missing or changed owner on a tenant row. Orphan, mismatched owner or wrong kind of parent, including a note, feedback replacement, token, upload part, workflow link, grade, job, publisher key, ticket, report, correction or retry part. A global row disguised as a tenant row, or the converse. |
| Decisions and feedback | Unknown outcome or priority, non-finite or out-of-range confidence, negative latency or counts. Only HUMAN_REVIEW and ABSTAIN may be pending or resolved. Only a resolution sets the final label, reviewer and resolution time. An abstention with no recommendation permits a null override. No observed label while pending. Reject an unknown rating or half an expected question and label. |
| Stops, identity and usage | Digest-specific hold with no agent, risk approval outside levels 2 and 3, incomplete lift or revocation where a pair is required, mutually accepted and revoked invitation, active membership with neither or both of user and pending email, machine role outside viewer or service, negative usage, more priced calls than calls or an unknown ledger purpose. A deployment hold is a named exception with a null organization. |
| Lifecycles | Illegal job, grading, promotion, claim, ticket or reservation state. Job progress outside zero through total, closed grading round with a live body, reappearance of erased text, duplicate active promotion for one owner and agent. Retry generation below zero, part outside the declared count, committed result without a status or stale claimant advancing a row. Preserve generation zero and legitimate intermediate states. |
| Chain and log | Wrong or absent writer on a new event, duplicate predecessor, malformed digest, unknown kind, owner inconsistent with subject or payload, malformed bridge, event or introduction leaf, illegal tile width or duplicate public statement. A lost event must never be repaired by changing a digest. |
| Protected values | Invalid envelope, wrong purpose or owner, disallowed cleartext, retired write epoch, two active versions of one key purpose, or both a live body and erasure metadata. Authentication of ciphertext and validation of signed documents also run at their readers. |

Check actual SQLite storage classes and byte lengths, non-finite numbers,
three-valued SQL logic and historical nullable fields. Preserve the older
writer fence's own diagnostic. Today `_fenced_by` recognizes a Postgres
check violation on the anchor and SQLite trigger errors broadly. Give new
failures distinct codes and test that a bad row cannot fence a good process.
A normal constraint failure can print the row in database logs. Use a
constant-message guard ahead of sensitive constraints, suppress statement
parameters and error detail at the server and pooler, and verify captured
errors end to end. No raw driver error crosses an API or logging boundary.

The database enforces the named structural rules. Policy evaluation, the
stop-order fold, versioned record validation, cryptographic verification
and independent detection of a rewritten history remain necessary.

## 2. Keys and rotation

### Custody and use

Replace the deployment-wide `PhiPolicy` key ring with a scoped key provider.
Keep a manager-held wrapping key outside the database. Generate independent
random 256-bit data keys per deployment, organization, purpose and epoch.
Separate case encryption, credential encryption, input and argument digests,
account digests and retry identity. Use distinct domain labels even for
different messages within a purpose. A deployment signer remains a deployment
signer. A shared chain has one history across organizations.

Persist only a **wrapped** data key, opaque manager reference and wrapping
version, owner, purpose, algorithm, epoch, state, creation and retirement
evidence. Enforce one active write epoch per scope in the database. Bind
the wrapping operation to the same context and authorize unwrap separately
from provisioning, signing, rotation and destruction. Resolve only configured
manager references. A row cannot choose an arbitrary manager, key or endpoint.
Keep an independent, monotonic record of revocations and destroyed epochs
outside restorable application data.

Version the sealed-value format. Authenticate deployment, store, exact owner,
purpose, key epoch, table, column and stable row and parent ids as framed
associated data. Include the agent for a connection and drop its token on
endpoint change. Use AES-256-GCM, fresh 96-bit nonces, an enforced issuance
limit per key including failed and concurrent draws, and a new epoch before
that limit. Prove nonce allocation across processes, retries and restores
before selecting the limit. Check size and format before decoding. Unknown
version, wrong context or failed authentication never selects a different
key, a plaintext parser or another organization. Restrict the existing
`v2` opener to positively identified legacy rows during migration.

Cover all six current kinds in `core/phi.py` and `_rotation.py` — input,
details, note, dataset, connection and written — and any new text store.
Keep `hash` free of patient ciphertext on new writes. Keep the protected
database latch even after a switch of mode. Session seals derived from
browser secrets retain the additional possession check of ADR-0006. Never
escrow a cookie or weaken a one-use claim to migrate it.

**Hosted** deployments use workload identity and a managed key service.
**A site without a cloud** can use a local key service under a different
system identity, via an authenticated, access-controlled socket and a
hardware-backed or separately unlocked root. Back up the root and version
metadata independently under split custody and rehearse loss of the machine.
A service that auto-unlocks from a secret beside its database is outside this
profile. The operator chooses custody, hardware, recovery quorum, jurisdiction,
provider and availability budget. Limit a deterministic in-process provider
to synthetic tests.

Move private keys and secrets out of environment variables, installer output,
command arguments, image layers, child environments and generated files.
Accept non-secret references and public trust anchors only. Use workload
identity or protected descriptors for bootstrap. Test actual process trees
including the site wrapper, cron, registry, bulk client and deployment
templates. Inventory nested JSON, URL user information, encoded keys and all
aliases, including values an SDK reads implicitly. Reject legacy secret
settings in the protected profile even when a manager is also configured.
A platform that injects a secret the process cannot exclude cannot claim zero.

Use a bounded cache indexed by full scope and version, with a hard expiry,
single-flight loading, cancellation, eviction on revocation and a cap on
keys, bytes and simultaneous fetches. No cross-process persistence. Measure
cold misses separately. Acquire a valid key lease before admitting paid
work and outside database transactions. Size it for the bounded operation
and drain. Never call the manager under a database lock. A cache hit cannot
override a missing, expired or revoked authorization. Recheck the active
epoch at the committing write, including unchained writes. Serialize epoch
changes with those checks. A check in a previous snapshot is insufficient.

If protection is unavailable, refuse dependent work before an upstream call.
Preserve access to a hold and to safe metadata. For a paid operation already
in flight, keep its ids, account for its usage and retry recording within the
existing bound, resealing outside the lock if necessary. Never call a model
again to recreate an answer. A cut commit is resolved first. If recording
cannot be proven, withhold release and report the existing incomplete or
unknown result without promising a safe retry. An emergency revocation
fences affected work, drains or isolates every holder and waits for all
leases to end before claiming loss of access.

### Four distinct changes of key

1. **Rewrap.** Rewrap each organization key under a new manager version
   with unchanged data-key context. Replace the envelope only if the old
   wrapping version still matches. Verify opening under the new one and
   inventory backup dependencies.
   The data ciphertext, hash epochs, retry identities and signed bytes stay fixed.
2. **Reseal.** Provision the new data key for readers first. Check all writers,
   then switch the single active epoch atomically with its evidence and refuse
   old seals immediately, even if the old key held zero rows. Read an owner's
   values by key and byte budget. Open and reseal outside the lock. In the
   opening, lock the candidate rows without waiting and compare owner, prior
   ciphertext, deletion state and current target. Update only unchanged rows
   with one event of ids and counts in the bounded write. Revisit skipped rows.
   A crash resumes by operation id and cursor, followed by a full sweep.
   Check all surviving kinds with the new key alone, including note commitments
   and applicable input hashes. Any unreadable or unaccounted value blocks
   completion. Do not turn a missing key into a successful erasure.
3. **Rotate digests and retry secrets.** Keep historical hashes and their
   epoch names. Today `server/app.py` derives idempotency from the input hash
   key, and `_review.propose_action` compares the arguments hash. Changing
   either identity can cause another execution. Decouple them before switching.
   For an existing reservation, use the original fingerprint algorithm and
   epoch. Search the bounded set of still-live lookup epochs under one atomic
   claim protocol. A hit keeps its ids, parts, generation fence, principal,
   route and original expiry. Serialize new claims with epoch changes so two
   instances cannot reserve under different epochs. Drain incompatible writers.
   If this cannot be proven, stop admission and wait out or reconcile every
   affected reservation before retiring its lookup key. Preserve stable
   decision and draw identities upstream. An action can outlive the retry
   window. Bind its natural identity to the original decision, name, arguments
   and applicable reason, with a separate protected tag or retained comparison
   epoch. If comparison is impossible, deny a new authorization. Never replay
   an execution start on the strength of a lost identity. Preserve the E6
   recovery identity separately if that design is adopted.
4. **Rotate signers.** Keep checkpoint, action release, engine log, registry
   log and registry signing authorities separate. Preserve introductions,
   overlap, previous public keys, trusted origins, pinned clients and historical
   verification. Preserve the registry formats that share one authority today.
   Provision a separate walk MAC when a non-exportable signer cannot derive
   it. Invalidate that optimization and rewalk on mismatch. Where signing now
   happens inside a transaction, such as registry approval, precompute over
   fixed candidate bytes, recheck all dependencies under lock and discard a
   stale result. A signature usable outside that transaction needs durable
   authorization before it can escape. The Postgres integrator currently
   signs locally under its own unchained lock. A remote signer needs a
   durable reservation of the exact successor, fenced by origin, predecessor
   and signing epoch, before leaving that lock. Sign outside the transaction,
   then recheck the reservation, mark, prefix, key and external head before
   committing. After a cut, reconcile the same signing request or stop.
   Never let two different successors be signed for the same reservation.
   Prove this across competing workers, restarts and key transitions.
   A signer outage cannot manufacture a release, publish an unsigned
   version or rewrite a log.
   Use [ADR-0035](ADR-0035-signatures-ready-for-a-post-quantum-algorithm.md)
   for any new or changed signed format, including verifier-first deployment.

**Retirement and destruction are different.** Retire for writing, restrict
old reads, verify dependencies and restore a retained backup before removal.
Destruction requires explicit authority, a recorded scope and disposition for
every dependent version, backup, replica, cache and recovery copy. Block it
on unresolved retention obligations. Require independent evidence of deletion
or permanent denial and test restoration from before it. An old shared key
cannot be destroyed for just one organization. A missing manager, stale
registry of epochs or unverifiable restore leaves the affected service closed.

## 3. Text, retention and erasure

### A closed inventory and a narrow path for text

Inventory **every** column in both catalogs, including binary data, generated
fields, keys, temporary tables and copies outside the database. Classify
each by owner, source, encoding, writers, readers, descendants, protection,
expiry trigger, deletion operation and permitted remainder. Record nested
document paths, dynamic keys, event kinds and opaque bodies separately.
Check the inventory against live test catalogs, migrations, actual writes
and type declarations. A pin of JSON keys cannot see inside a sealed value.
A new field with no classification or no exercised disposition fails CI.

Use opaque, non-string types for case text, drafts, action arguments, notes,
sensitive metadata and secrets. Default representation is redacted. Disallow
generic serialization and interpolation. Unwrap only in reviewed adapters
for a named purpose, such as policy input, provider submission, an authorized
audited read or sealing. Build audit payloads, public documents and telemetry
from closed types for codes, counts, validated identifiers and commitments.
A request string does not become a safe identifier by truncation or a type
cast. Enforce the boundaries with type checking, source checks and canaries
through actual serializers. Keep ADR-0027's human review and explicit release
rules. Changing retention must never change a verdict or reveal a draft.

- **Full input under encrypt.** Seal input and evidence separately. Keep
  held texts and action arguments only through their permitted notes. Review
  and feedback notes have their own checks. Erasing one note clears its body
  and salt. Erasing a decision clears its input, details and all its live
  notes and starts removal of every derived copy. A grading item loses text
  and context together at closure, expiry or applicable erasure.
- **Hash or an agent keeping hashes only.** Omit input, evidence, held text
  and stored action arguments. Deployment `hash` also refuses free-text
  reviewer notes, improvement datasets and stored grading bodies. Agent
  `store_input: hash` by itself does not impose all those deployment rules.
  Check pre-existing rows independently of the current policy.
- **Off and legacy.** An `off` full record can hold input and evidence in
  immutable `decisions.record`. Legacy plain notes and grading bodies need a
  real sweep. Report immutable exposures explicitly, including prior hold
  reasons, references and signed documents. Do not declare a clean database
  because a mode changed. Refuse protected enrolment while prohibited text
  remains. Preserve a restricted legacy history or retire it under a separate
  authorized disposition.

For new writes, keep free-form reasons, references and comments out of
immutable events and repeated record fields. Where necessary store a sealed
body apart and commit to it with a fresh salt kept only with the body.
Require structured references where equality affects governance or stop
ordering. Update both sides of `StopOrder._lapsed` together. Preserve the
meaning of the original approval and decision, and test historical and new
records together. The existing choice to attribute actions to verified
identities is separate from case text. Any change to identity disclosure or
signed public reasons requires its own contract and retention decision.

### Deletion follows the copy

**Interim protection at engine /5.** Each improvement dataset now requires the
complete, verified set of live sources. Validate its original bytes and creation
event, authenticated owner, version lineage, resolved reviews and exact inputs.
One erased, purged or unverifiable case blocks the version. Compare the chain
head in the same transaction that publishes a dataset, proposal, job, progress
or report. Revalidate cases outside the lock. This check covers operations
started after committed erasure and serializes publication with erasure.
Admission covers one case. An admitted case can finish its provider draws
and retries after erasure. The next case needs fresh evidence. Refuse
recognizable review exports as ordinary uploads, including when reopening
existing versions. This cannot identify copies stripped of their provenance.
The original sealed dataset remains in storage. All processes must run the
protected implementation before relying on this application policy. An older
process at the same writer mark lacks it.

**Durable cleanup in a later migration.**

Store a scoped lineage edge from each copied case to the source decision
and each derivative. Require source eligibility in the transaction publishing
a copy. For improvements prefer references with a checked source read, or
individually erasable case bodies where fixed snapshots are required.
An existing whole-dataset seal is one deletion unit. If one case goes,
disable that version and erase its body. A replacement containing surviving
cases needs its own checked digest and provenance. Never edit a version behind
its old digest or silently score a smaller dataset. Block affected jobs,
proposals and later reads. Preserve only verified text-free counts and
historical commitments. Keep earlier authorized results distinguishable from
a dataset still available to rerun.

1. Resolve an authorized request to exact owner and source ids. For a purge
   fix one evaluated UTC cutoff and boundary rule. Include the source's
   original expiry in every copy. A copy cannot extend its lifetime.
2. Prepare a restrictive intent outside the database before deleting. Commit
   the scoped denial, exact targets and evidence together, then confirm the
   durable intent independently before acknowledging completion. If a cut
   leaves intent unresolved, deny access until reconciled. Order the denial
   with new copies, reads, grade closure, rotation and jobs. A reader
   holding an earlier snapshot must finish before acknowledgement or
   hold a current read lease through disclosure. Denial blocks new leases
   and waits for existing holders to
   finish or be fenced. Cover stale caches and in-flight outbound work too.
   Apply restrictive intent to restores independently of the database.
3. Delete bodies and salts and revoke derived access in bounded, restartable
   transactions, with evidence and progress committed together. Use an
   indexed work list for high fan-out. Keep a tombstone for absent rows.
   Disallow later writes that reintroduce erased content. Report pending,
   complete, blocked or incomplete separately. An interrupted run cannot
   report completion. Keep the existing synchronous contract for work it
   promises, or version it before introducing a pending response.
4. At runtime reconcile every targeted lineage edge and count against the
   durable work list. In synthetic acceptance tests scan the entire resulting
   logical store, including decrypted survivors, caches and regenerated
   outputs. Test a restored pre-erasure copy behind a
   closed interlock before it serves a read. Separate loss of online access
   from physical expiry of WAL, snapshots, replicas, old exports and copies
   held by recipients. Never promise to recall data already delivered. For
   each copy name its custodian, expiry and proof or report an outstanding gap.

Preserve E5 claims C1–C7 under ordinary erasure. A caller needs its own answer
and salt for C4. A missing decryption key does not verify a note. Keep the
original bytes for every retained hash and verify both logs. In-place
redaction of an old payload would lose C3 and could break stop, attribution
and signed-row verification. This proposal does **not** enable that operation.
Keep text out of the immutable archive before publication. E5's selected
six-year hosted log retention is no authority to retain patient text for
six years. Keep E4 response replay, E5 inclusion and E6 policy replay distinct.
No replay may recover discarded text by asking a model again.

## 4. Verification and scale

A page of 2,000 events does not bound `AuditStore._verify`. Full verification
loads decisions and records, subjects, versions, grades and optionally notes.
It also retains settlement, stop and event state. The registry's `verify`
loads events, every committed row family and archives. `phi_check` can hold
whole families and all failures. E5 measured a streaming Python **export**
check at one million events in one stream. That result says nothing about
the full database verifier's peak memory. The TypeScript checker held
the tree when this was written. It now streams the export as well (2026-12-19).

Use one fixed, authorized snapshot for each full verification. Take its head,
count and checkpoint cut. Stream by key and byte budget, preserving sequence
gaps and exact original bytes. Batch parent lookups and compare both directions
so a deletion, an extra unchained row or an orphan fails. Use bounded,
protected temporary indexes for the fold over subjects, decisions, notes,
grades, workflow order, active stops, starts, last versions and publications.
Keep no case text in scratch. Cap scratch bytes and findings in memory, stream
the full findings to an authorized sink and count them. Verify archive bytes
incrementally. Preserve the existing refusal order, first bad sequence and
legacy findings. Compare against the full implementation and planted faults
on small snapshots. A lost snapshot, time or space limit is **incomplete**.
Restart from a new consistent cut unless the identical snapshot is provable.
Measure long snapshot age, dead rows, WAL growth and cleanup after a crash.

Measure the actual priority expression and stable `created_at, id` tie break
in `pending_reviews`, including ratings, workflow followers, notes and the
chained read when authorized. Trial an owner-leading partial index matching
that order, with a separate agent-filtered plan only if needed. Use indexed
keyset pages for maintenance, including written bodies and retry parts.
Bound both rows and bytes before materialization. Keep the public ordering,
filters and cursor contracts. Partitioning, sharding, group commit and a new
scheduler need their own evidence. None is a prerequisite for the census.

### Proposed acceptance budgets

These are **trial ceilings**, to be frozen with a reproducible runner and
fixture before a qualifying run. They are neither measurements nor service
guarantees. The plan specifies the workload, controls, sampling and soak.
A miss blocks acceptance. Publish the result before proposing any revised
profile. Keep all existing tighter gates.

The owner approved these ceilings on 19 December 2026, before any qualifying run, as
`tests/baselines/scale-profiles/qualifying.json` states them.

| Operation on the plan's profile | 1,000,000 events | 10,000,000 events | Peak memory per measured process tree |
|---|---:|---:|---:|
| Full engine verification including notes, order, rows and log | 300 s | 3,000 s | 1 GiB |
| Full registry verification including archives, statements and log on its own fixture | 300 s | 3,000 s | 1 GiB |
| Export verification, each implementation separately | 90 s | 900 s | Python 512 MiB, Node 2 GiB |
| Review queue, first 50 through HTTP, each tested reader and filter | p99 500 ms | p99 500 ms | 512 MiB per serving process |
| Retention, complete fixed 10% backlog with its evidence | 120 s | 1,200 s | 512 MiB |
| Signed-in encrypted decisions, 8 callers, each delay and path | p99 750 ms | p99 750 ms | 512 MiB per serving process |

Use the same machine, fixture and service budget for paired runs. At equal
size allow at most 10% loss of median throughput and 15% increase in p50
and p99 on the warm path. Also compare the protected ten-million run with
its protected one-million run. Require the same limits for online operations
and at most twelve times the elapsed time for ten times the offline work.
Test cold start, key misses and refresh separately. A warm data-key hit
requires zero unwrap calls. Proposed bounds are one coalesced fetch per
cold scope, purpose and version, 250 ms total added wait per request
including binding and any required signature, clamped to its remaining
deadline, and zero manager calls while holding a database lock. A cold miss
that exceeds the bound must be counted as a refusal, never dropped from the
report. Include all background work, signer delay, physical storage growth,
provider calls, retries and cost per million operations.

Preserve the current trip baselines, including 19 for a signed-in encrypted
AUTO decision and 26 for its keyed form, and the single client write
statement under the chain lock. Record server work inside triggers and
policies as well. Do not relax the lock, connection, refusal, liveness or
hold budgets to buy throughput. A fast run that loses decisions, serves a
foreign row, skips work or suppresses an alert fails.

## 5. Compatibility and outstanding choices

Ship recognition, inventory and dry runs before any change in representation.
Keep [ADR-0028](ADR-0028-an-older-writer-is-refused-by-the-database.md)
in force. Until an E6-compatible bridge is accepted, shipped and proven,
a new table, column, constraint, policy affecting writers, document meaning,
event kind or payload change uses a named migration and a fresh writer mark
for each affected store. Resolve mark numbers against the shipped predecessor
at that time. Never edit a released pin. Rehearse expansion, population,
activation, interrupted activation and forward repair on both databases.
A compatible expansion under an unchanged mark needs E6's actual predecessor
proof. A nullable column is insufficient evidence.

Before protected cutover, stop and drain old processes, signers, jobs and
unchained writers. Revoke their access. Verify an independent restore point
and both catalogs, parity, new roles, active key versions and recovery
denials. A partly migrated pair stays closed. Once protected data has been
written, ordinary rollback across the boundary must refuse. Never lower a
mark, reuse a retired key, replay an opening attestation or rewrite an old
event. Require an independently reconciled restore under hold before serving
a recovered store. A proposal for such recovery cannot satisfy that gate.

The operator still chooses custody and availability, treatment of restricted
legacy histories and retained copies, and the funded machine and soak
profile. Independent trials decide the binding mechanism, SQLite guarantees,
index choices, cache lifetime and throughput limits. The open cross-organization
latency work in E3 and pending E4 retry routes retain their own acceptance
criteria. E7 changes neither the release decision nor any clinical claim.
