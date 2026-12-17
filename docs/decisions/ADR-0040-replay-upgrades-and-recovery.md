# ADR-0040. Replay, upgrades and recovery

## Status

Proposed on 2026-12-12 and revised after independent design review. This is the design for wave E6 of the
engineering program. It changes no running service, release, policy or retention setting.
Mendari remains in research preview. The build plan is `notes/plans/e6-replay-upgrades-recovery.md`.

Amended on 2026-12-16, before any release stores a member: the engine's version in a member
is provenance and decides nothing, the member holds no identifier but the agent's digest,
a scan tells an intact record past the reader's limits (`envelope`) and an untagged record
out of its place in the chain (`order`), and `/6` takes no object its predecessor does not
recognize. What exact scores reveal is now stated. Each is in its section below.

The baseline is `9093244f`, with E5 in progress. Its engine writes `mendari-engine/5` and
its registry writes `mendari-registry/4`. The local `v0.5.0` tag (`99732607`) writes engine
`/5` and registry `/3`. The difference matters to every upgrade test. Resolve the actual
predecessor again at each release. Nothing here assumes a later tag exists.

## Decision

The three promises in the [engineering standard](../engineering-standard.md) have different
tests and different kinds of evidence.

| Statement | What the operator can do | What must fail the build |
|---|---|---|
| 7 | Run the policy offline on one stored decision. Before upgrading, list the decisions whose policy results would change. | A historical result differs, a required record cannot be replayed, or the candidate changes a result absent from the release notes. |
| 8 | Try the new layout with the previous release, then change who can write. Rehearse the way back on synthetic data. | A published contract breaks, a previous test misses the layout, a fenced write succeeds, or the advertised rollback loses a protection. |
| 9 | Recover on a fresh target with automation held, even if the old database and host have gone. | A revoked right, erased value or spent authorization comes back, a required input to recovery is missing, or a drill misses its loss or time bound. |

The unit of replay is the **policy evaluation at the decision's commit**. The unit of
compatibility is a **published producer and its consumers**. Recovery needs both the last
restorable database prefix and an **independent journal of restrictions and effects** that can
outlive it. A signed audit head proves commitments. It cannot restore missing rows.

## 1. Replaying a decision

### The boundary

Start after validation, provider aggregation, calibration, `expected_scores`, linkage and
`actions.distinct` followed by `actions.check`. End with the decision's original review
state, the fate of its written outputs and each action proposed **with** that decision.
Re-run rule selection, thresholds, every cap, shadow evaluation, gates and dispositions.
Preserve the checks the engine made on arguments as facts. Without the arguments there is
no second validation. Later requests, reviewer verdicts, releases, starts, effects and
provider behaviour are outside this computation.

There are three separate operations.

- `mendari audit replay --record FILE` reads exactly one stored record or its self-contained
  replay member. `-` reads standard input. `--candidate` also runs the installed candidate
  against the same facts. No database, keys, agent files, clock-dependent policy lookup,
  credentials, provider, model, target, or network is needed. The command issues no token.
- `mendari audit replay-scan --db DB --org ORG --candidate` reads the original stored bytes
  in bounded pages, validates the decision against its chained digest and initial events
  and lists changes by decision UUID. An explicit `--all-orgs` is a deployment operator's
  alternative. `--export-inputs` writes just the replay members to a new private file.
  The file command can stream that format with `--records FILE`. A scan never calls
  `get(reader=...)`, opens evidence or notes, chains a read or exports an input.
- A retried HTTP request remains [ADR-0037](ADR-0037-the-retry-contract.md)'s operation.
  It may be incomplete or gone. Neither command reconstructs that answer.
  [ADR-0039](ADR-0039-the-log.md)'s inclusion receipt and salted answer commitment stay
  separate. A file alone can show agreement with itself. Authenticating the source needs
  a trusted external checkpoint or a verified inclusion proof and the committed record
  digest. Report these two results separately. A bare projection has no proof of origin.

### What the current implementation loses

`DecisionResult.policy_inputs` lives only in memory. `to_record` removes actions, relabels
resource references and starts from `to_dict`. `Answer.to_dict` rounds confidence, each
probability and the score to six places. Neither that view nor the primary confidence
column suffices. An action event lacks the original dispute and gate inputs. The current
registry, workflow, holds and approvals may all have changed.

Two synthetic probes against this checkout demonstrate why full precision matters.

- A confidence and a probability one representable value below `0.9`
  (`0x1.cccccccccccccp-1`) and a score one below `2.0` (`0x1.fffffffffffffp+0`) each
  failed its inclusive minimum in `matches`. After `Answer.to_dict` and reconstruction all
  three passed on Python 3.12.12.
- For probabilities `a=0.1, b=0.2, c=0.3, d=0.4` and condition labels
  `[a,b,c,a]`, the expression in `matches` sums a `frozenset`. On Python 3.11.14,
  `PYTHONHASHSEED=0` visited `c,a,b` and gave `0.6000000000000001`. Seed 2 visited
  `c,b,a` and gave `0.6`. At a minimum of `0.6000000000000001` the first passed and
  the second failed. Python 3.12.12 and 3.13.8 gave `0.6` on both seeds.
  Sorting the labels or changing the sum in the live path can change a decision.

### The stored format

The new writer adds `record_format: mendari.decision-record/2` and a `policy_replay`
member to the canonical JSON in `decisions.record`. The latter is a closed union with
`format: mendari.policy-replay/1`. A prior release's untagged record is read as legacy
`/1`. Never backfill it from rounded answers, prose or a present-day agent. A `/2`
record lacking its required member is corrupt. A newer format cannot be read as legacy.

Every replayable member has the engine release, policy revision, arithmetic revision,
manifest spec revision, agent content digest, the branch below and separate `facts`
and `observed` objects. The initial policy revision is `mendari.policy/1`. Its
release index names the supported arithmetic profiles and manifest revisions. The
engine release is **provenance, never a gate**: a version a release can be tagged with, at
most 32 characters. Support is decided by the format, the policy, the arithmetic and the
manifest's spec alone. So a release that changes the meaning of any fact raises `policy` or
`format`, never only its own version, and every release at a shared mark reads the records
of the others, after a rollback too. The
digest identifies the original agent. It cannot prove that a reduced policy is all
that agent's files. The original store and chain bind the projection to the decision.
Revisions select a finite, reviewed table **compiled into the installed package**. No
imports by name, class construction by name, installed old wheel, pickled object, script,
pattern, schema, URL, file path, prompt or executable configuration comes from a record.
Use only inert, typed values. Never build an `Agent`, a provider, a validator for an
agent's schema, or a `Decision` from this input.

| Branch | Facts the evaluator receives | What counts as a success |
|---|---|---|
| `policy` | The following tables of policy inputs and checked proposals | Exact agreement of the recomputed structural result with the observation |
| `refused` | Counts of rejection and unreadable items, default priority, limitation and workflow facts, shadow flag, fallback and declared-action presence | The pre-policy branch yields BLOCK, no recommendation, no rule or proposals, no pending review and the correct shadow state |
| `unreadable` | Positive unreadable count with zero rejections, the same applicable defaults and caps | The pre-policy branch yields ABSTAIN, no recommendation, no rule or proposals, pending review and the correct shadow state |

The latter two are reported as `no_policy` with their branch and a separate consistency
check. Refusal wins when both apply. Use the existing `lowered` behaviour for the workflow
cap. Never call `apply_policy` for either. A provider error that leaves no primary answer
still runs policy. A request refused before a decision exists has no record to replay.

For `policy` keep exactly the following data. Ordinals are zero-based within this record.
Use ordered arrays for ordered maps, even though the surrounding JSON sorts object keys.
Distinguish missing, null, empty and false wherever the engine does.

An ordinal is a wire value. The adapter resolves it to a checked, typed reference.
Use an explicit absence test at every optional reference, including the primary
answer, recommendation, rule, slot, declared action and per-label cap. A reference
to position zero must remain present through the shared kernel and its renderer.
Passing raw integers to existing truth-value checks can turn a prohibited first
label into an automated decision.

| Fact | Representation and meaning |
|---|---|
| Policy | Primary question, default priority, fallback presence, risk level, review and auto thresholds, per-label automation flags and optional thresholds. The ordered rules have condition question, label list, confidence, probability and score bounds, outcome, optional recommendation and priority. A rule's identity is its position. |
| Answers | Question and label ordinals, final selected label, exact confidence, probability pairs by label and exact optional score **after** score filling. A missing answer is distinct from a zero. Keep failures independently, including a failure beside an answer, with closed error categories. |
| Variants | Slot ordinals in the order `automation_requires.items()` iterates, allowed variant ordinals in order, and the running variant per slot, including missing. Keep the first failing requirement observable. |
| Governance and stops | Override absent, fixed or stored, and its effective `allow_auto`. No approval id, whether from the store or a callback: the policy reads none. Keep the final operator hold facts, unavailable-read flag, origin approval and recall facts, quota and shadow separately. Keep the difference between a hold and a reason to send an agent rule's BLOCK to a person. |
| Other caps | The sorted distinct translated set positions, first-occurrence EHR limitation positions, canned presence and ordered provider cap classes with local equality groups. Preserve `Signals.reasons()` order and coalescing across calibration, repeat and check. Keep workflow upstream states and same/other version in the order read, with local references for the ids used in cap grouping. |
| Actions | In final distinct order, an ordinal per proposal, its declared action ordinal or null, refusal code or null, effect, `allow_auto`, dispute and `free_text` flags. A repeated declared name can have several different proposals. Keep absence of an actions member distinct from an empty list. |
| Texts | Only which declared output positions were present. The review state determines `held` or `not_released`. |

Use the same ordinal for equal values within each relevant namespace, including a primary
label used by a rule, its threshold override and its answer. Derive ordinals from declaration
order, with a separate stable order for facts first encountered at run time. Preserve the
actual equality, ordering and truth tests the policy uses. For example an empty hold source
is filtered before composing the hold. A nonempty origin list affects vouching separately.
Never recover these distinctions by splitting the final hold string. A separate
binding array maps names **already present** in the original record to these
ordinals. For example the nth entry maps the nth canonical answer key to a question
ordinal, with another such array for its probability keys. Declaration-only
symbols need no name binding. An explicit reference on a selected
recommendation links it to the primary label, even when the primary answer is absent.
For a declaration-only value check its position and presence. Without the original
agent a checker cannot independently establish its spelling.

**No new patient content.** Neither keys nor values in the new member may contain input,
evidence, outputs, arguments, undeclared names, arbitrary identifiers, free-form labels,
rule names or explanations, fallback text, approvers, references, attesters, origin or hold
messages, provider strings, exception details, paths, resource ids, request keys, salts or
tokens. Even declared names and apparently harmless short strings can carry text. Use
closed tags, position and equality references. No new hashes of guessed text. Never trust
a caller-supplied string just because it matches an identifier pattern. Only the engine's
bounded format and version constants and the agent's validated digest have text
representations beyond closed codes and numbers. That digest is the member's only
identifier. It names no decision, upstream decision, approval or action, not even by an
opaque id the store issued.

**What exact scores reveal.** The record rounds to six decimals. The member keeps all 64
bits of every confidence, score and probability, since the policy compared those bits. (The
row's `confidence` column already keeps one of them unrounded.) An agent's service chooses
its numbers, so a careless or hostile one can hide an identifier in digits the record does
not show, and no erasure removes it. Somebody who can run the same agent can compare a
guessed input's scores with the kept ones. Six decimals already allow some of this. Exact
values for every label make it stronger, and they outlast the input and the key of its hash.
Do not round only the member: replay would then judge other numbers. Rounding before the
policy could change decisions and is not approved. No view or export shows the member.

`observed` contains the outcome, recommendation ordinal or null, priority, selected rule
position or null, fallback selected, ordered structural reasons, `held_from` or null,
initial review status, output states and ordered action results (position, disposition,
reason code and applicable online/offline check). It is computed from the live result.
The evaluator receives **facts only**. Feed the output of the evaluator to a separate
comparator. Never use the stored outcome, selected rule, reason list, dispositions or
`held_from` to steer evaluation.

Reason equality means the ordered policy branches and their typed arguments, including
which cap applied and whether it changed the outcome. Record codes where a branch emits
a reason, before human rendering. Keep the original renderer and its string deduplication
for the live API. A sentence can contain a name, an attestation or arbitrary policy prose.
Offline replay does not regenerate it or infer logic from it. Compare rendered reasons
byte for byte on synthetic live cases as a separate regression check. A prose-only change
is a presentation difference. Never describe a structural match as reproducing text.

### Exact arithmetic and one policy

Represent every real policy operand by the 16 lowercase hex digits of its big-endian
IEEE 754 binary64 bits. Preserve signed zero. Reject infinities, NaNs, booleans masquerading
as numbers and out-of-domain probabilities. For each historical revision use the
actual accepted range and comparison semantics. A legacy inverted score interval is
admissible where its manifest allowed it. Retain both bounds and reproduce its
comparison. A later validation change needs a new compatibility decision. Do not re-normalize or
infer a score from the rounded answer. The saved score is already the one used. Keep
the live validation contract for each kind of answer, including partial provider failures.

Factor the reduction in `core/policy.py:matches`. For each probability condition with an
answer, capture the actual traversal of `frozenset(condition.labels)` as an array of
label positions, with exactly one of each distinct member. Keep the vector itself
separate. Include unvisited rules for candidate comparisons. Missing mass terms are
`0.0` as in `get`. At capture use the same iteration and built-in `sum` as today.
Save the exact reduction as a cross-check, never a comparison bit. Replay reconstructs
the terms, checks the permutation and redoes the arithmetic in that order.

- `left64/1` adds each term to a binary64 accumulator starting at zero.
- `compensated64/1` starts `hi` and `lo` at zero. For each term `x` form `t = hi + x`.
  Add `(hi - t) + x` to `lo` when `abs(hi) >= abs(x)`, otherwise add `(x - t) + hi`.
  Set `hi = t`. Return `hi + lo` when `lo` is nonzero, else `hi`. Each operation is
  binary64 in the stated order. The supported terms are finite, nonnegative and bounded.

In a local probe of 10,000 normalized vectors each, the first agreed with Python 3.11.14
and the second with 3.12.12 and 3.13.8. This is evidence for the fixtures, no guarantee
for a new interpreter. Require bit equality with the live reduction at capture and with
the saved reduction in historical replay. A disagreement is an arithmetic failure.
A candidate first runs the historical check. Then run the candidate kernel once with
the recorded arithmetic profile and once with the target runtime's reducer on the
same saved traversal. Report policy drift and runtime drift separately, even when
only the mass changes. Include the source and target profiles in each difference.
A different live order in a future process cannot be predicted from an anonymized name.
A new ordering policy needs its own version, comparison on synthetic original names and
an explicit limitation for unavailable original operands. Do not silently fix live order
in E6.

Extract the smallest read-only input types consumed by the real rules. Let the live
`PolicyInputs.apply` and the historical `/1` adapter call **the same** `apply_policy`,
`matches`, `lowered`, `action_stops`, `gate_of`, `disposition` and `check_of`. Share
`_policed`'s stop composition and the pure part of `Decision._acted`, leaving id creation,
argument hashing and presentation at the live boundary. Share `workflow_runs.caps` on
the captured upstream facts. Use an inert view of a checked proposal, never a dummy
argument object that could pass a second validation. A dispute enters `gate_of` through
`agreed`. Do not invent an additional step-8 stop for it. Leave evaluation's
`operating_point` caller working. A later change to the policy freezes the previous
reviewed kernel and its constants in the package before editing the current one. It may
share unchanged functions covered by all historical vectors. An unavailable revision
fails explicitly. There is no fallback to the latest policy.

### Integrity and equivalence

An exact policy match and an intact record answer different questions. Two adjacent
binary64 values may yield both the same displayed value and the same decision.
A detached replay proves structural agreement only. It cannot prove the origin or
integrity of the supplied operands. To report authenticated integrity, require the
original canonical record bytes, their exact digest in the matching decision event
and verification back to an independent signed head or checkpoint. Report the
anchor and its scope. Authenticate later action events separately. A receipt
for the creation event alone covers none of them. If an anchor is unavailable,
report that limitation.

For record `/2` reject duplicate members, extra members, non-canonical encodings,
invalid UTF-8, unknown versions and trailing bytes before display or evaluation.
Compare the original bytes with the canonical encoding and hash the original bytes
directly. A parse followed by hashing the reserialized value can hide an extra
member or whitespace. Preserve the historical reader for `/1`. Never let a malformed
new-format record fall back to a historical decoder.

### Capture and verification

1. Build the immutable, text-free facts at each call to `made` inside `Decision.decide`,
   including the call inside `rebuild`. Pass the current `Basis` values explicitly.
   `approval_id` is currently attached to the returned result **after** recording.
   Snapshot it sooner. A moved approval may be replaced, revoked or expired at the chained
   timestamp. A moved registry stop changes vouching, the treatment of BLOCK and gate
   inputs. Keep a conservative stop even if lifted before commit. Capture what the policy
   used, without claiming every fact was re-read under the lock.
2. For shadow decisions run the same two evaluations as `_policed`. Remove **only** the
   shadow component in the second. Preserve quota, operator and origin stops, action,
   provider and workflow caps. For the two pre-policy branches `held_from` is the branch
   outcome in shadow mode. For a live decision it is absent.
3. In `core/audit/_decisions.py:_prepared` add the store-only member before canonicalization
   and `record_sha256`, outside the lock. The same statement commits it with the row,
   events and key guard. A rolled-back attempt owns nothing. A cut commit uses
   `_recorded_already` and its committed event hash first. Retries of the same result give
   identical replay bytes. A rebuild keeps action ids and answer salt but recomputes the
   facts, observations and commitments. A third moving stop keeps usage only.
4. Keep `DecisionResult.to_dict`, the three JSON decision routes, the FHIR and CDS views,
   the E5 answer projection and E4 retry bodies unchanged. Remove internal members in the
   shared display reader (`_base._record`), including its bounded legacy path, and audit
   every direct JSON reader. `_replay.replay_decision` currently copies the record to the
   HTTP answer. Verify the **unstripped** text in `_verify._kept` and the read-only scan.
   Compare action observations with `source=answer` proposals in chain order, ignoring
   request proposals and later resolutions. Compare held positions with `output.held`.
   Check common fields against the row and the original record, including the rounded
   projection where present. Never substitute today's review state for the initial one.

`hash` and an agent's `store_input: hash` need no exception. Under `encrypt`, erasing or
purging `decision_inputs` and notes or retiring a key leaves the same replay bytes. The
retry route still reports erased or unavailable data by its own rules. Existing `off`
records with `store_input: full` can contain plaintext in the immutable record. An old
database can contain those records even after a mode change. E6 neither copies their
content into replay nor promises to erase it. The scan uses the projection only.
Scope the scanner at the first SQL read. Join the decision to its creation and
action events, match the organization in each original payload and constrain each
note to its owning decision. Require an authenticated, explicitly scoped principal
for tenant scans. A deployment-wide scan needs an explicit operator capability.
Recheck these predicates on resume and in the command-line and library paths.
Treat replay data and exports as restricted decision metadata under the same tenancy
and retention boundary as the audit record. Exact scores and the pattern of caps can themselves reveal information.

### Limits and failure semantics

`/1` is canonical UTF-8 JSON with a closed field set per variant. Reject duplicate keys,
trailing data, invalid Unicode, wrong scalar types, unknown codes, contradictory branches,
cycles, duplicate identities, out-of-range references and inconsistent counts before
evaluation. No coercion or silent truncation. Use the following initial ceilings, inclusive.

| Resource | Limit |
|---|---|
| Replay member | 1 MiB encoded, depth 16, 100,000 JSON values, 256 bytes per string including keys |
| Detached full stored record | 32 MiB, depth 65. Export the member from the store for a larger configured input. |
| Policy | 256 questions, 255 labels each, 16,384 total label cells, 512 rules, 8,192 condition label references, 256 slots and 4,096 variant references |
| Decision | 512 checked proposals in aggregate, 8 output positions, 16 direct predecessors, 199 upstream decisions, 2,048 cap entries, 4,096 reason entries |
| Stream | Bounded line reader, one member per line, 1 MiB plus newline. At most 128 rows or 8 MiB of projections per database page, whichever comes first. |

Validate token counts and depth before building nested objects. Bound sizes on the writer
as well as the reader. Paginate using the creation event's sequence and a fixed end
point, allowing sequence gaps. Retrieve large records singly by bounded byte ranges and
hash the original bytes incrementally. Never ask the driver to materialize an unbounded
row or use an unrestricted `readline`. A scan that loses its snapshot or reaches its
budget reports the last verified position and the pinned end hash. Recheck both on resume.

These are new format limits. Some local manifests and Python callers have no corresponding
aggregate bound. Check projected worst-case shape at load and in the upgrade preflight.
An unsupported deployment stays on its existing release until the limits have been
tested and adjusted or the agent upgraded. Do not turn a paid decision into a different
outcome or discard its record for replay. If the producer encounters an unrepresentable
fact, write only a bounded `unavailable` marker and fixed reason in place of the member's
facts, raise a content-free alert and count a coverage failure. This includes a direct
`AuditStore.record` with no genuine evaluation basis. Such a row never counts as replayed.
No release may claim universal coverage on the strength of a filtered corpus. Publish
the first emitting release and the supported envelope, and keep statement 7 open for any
uncovered decision in the promised population.

Results distinguish `same`, `changed`, `no_policy`, `legacy`, `unavailable`, `unsupported`
and `invalid`. Report historical and candidate results separately. A mismatch names the
field, rule or proposal position and closed codes. No raw record, free text, input-derived
path or parser exception is echoed. File input is identified by ordinal. A database scan
may name the authorized decision's UUID.

`invalid` from a scan means a record that does not agree with itself, its digest, its row or
its place in the chain. Two cases have evidence codes of their own.

- **`envelope`.** The bytes match the chained digest and the record is only past a limit of
  this reader's on the whole of it: 32 MiB, depth 65, 1,000,000 values or a lone surrogate.
  It is `unavailable` and authenticated. A record past 32 MiB is hashed in the same bounded
  ranges and not kept. Any other is read once to its end, to tell it from a malformed one.
  A detached file has no digest to check, and stays `invalid`.
- **`order`.** An engine that tags records tags all it writes, and the mark fences the one
  before it. An untagged record created after a tagged one, in the chain's order, is
  therefore `invalid`, also where it is past a limit of the reader's. The unhashed `writer` is no evidence of it. A scan of one
  organization compares only its own records. The summary gives the first tagged place, and
  a resumed scan reads that record again before relying on it. Without it the scan says the
  order was not checked, and exits 2.

A store that has been upgraded keeps its `legacy` records for good, so every scan of it
exits 2. `--accept-legacy` keeps those before the first tagged record from raising the code.
The scan still exits 2 if it replayed nothing, or for any `invalid`, `unsupported` or
`unavailable` row. Without the option nothing changes.

Exit 0 means all required checks agreed, 1 means
a difference, 2 means incomplete or invalid input, with 2 taking precedence. Count every
row, including no-policy and unsupported rows. A skipped row is never agreement.

### A corpus with every release

Commit actual synthetic stored records, projections, original proposal and output facts
and expected results from each emitting release under `tests/vectors/replay/<release>/`.
Freeze ids, time and randomness in the harness. Use the real store and the real policy.
Keep one set per arithmetic profile and the order-sensitive cases under multiple seeds.
Use `hash` or sanitized synthetic `encrypt` records with no sealed bodies. Exercise
`off` only in disposable tests. Do not retain a database, an agent's input, model output
text, note, token or salt in a vector. Prior releases supply genuine legacy examples
and a refusal test only.

CI verifies the immutable index and hashes against the previous tag, regenerates the
candidate set from its built wheel and exercises both historical and candidate evaluation
on every set. A historical mismatch always fails. A candidate difference requires an
exact, machine-readable entry in that release's changelog naming the set, case, fields,
before and after structural values and rationale. Reject missing, stale, duplicate or
wildcard entries. E6 expects **zero same-profile policy changes**. A cross-profile
change such as the 3.11 example above must appear in the runtime comparison and
the applicable upgrade notes. Keep the original expected results even after a
documented change. A release comparison is conditional on the same checked facts.
It cannot predict new inputs, a changed agent, a different provider draw or new external
governance. Use the scan to report the actual affected records in an installation.

## 2. What an upgrade is allowed to change

### Published contracts

Publish a release index with a version, digest, producer, consumer and compatibility
direction for every contract. Use OpenAPI 3.1 documents and JSON Schema 2020-12 with
local, versioned `$id` and closed references. Include executable semantic predicates
where a schema alone cannot express agreement. Keep release snapshots immutable and
build them from pinned artifacts in clean environments. A diff of generated filenames
or top-level property names cannot establish compatibility.

| Surface | Baseline and check |
|---|---|
| HTTP | Generate `app.openapi()` in all four contract worlds, SMART Backend Services and the standalone and mounted registry. Inventory hidden operations against the actual routes. Track methods, paths, query and header behaviour, defaults, media types, bodies, success and failure status, auth, scopes, retry and receipt rules. Give weak object schemas meaningful response contracts. Exercise actual published callers. |
| Agent | Version the manifest (`spec_version: "0.4"` here), provider configuration and the separate engine-to-service HTTP protocol. Pin `providers.agent.request_body` and `validate_response` against `agent_kit.Case`, `respond` and the starters, both directions across releases. Include omitted versus empty fields, ordered choices and score levels, service identity, idempotency, response limits, actions, output names, probabilities, error and usage semantics. |
| Stored record | Schema for every emitted record revision, including variants for missing optional fields, PHI modes, shadow, workflow, refusals and `policy_replay`. Validate original canonical bytes before display filtering. Old hashes remain verifiable. |
| Chained events | One schema and semantic checks per **store, kind and revision** including the envelope, subject grammar, binding, payload, nullable fields and nested values. At this checkout the pins list 65 engine and 29 registry kinds. `key.revoked` exists in both. Require exact inventory equality and positive and negative vectors for each. |

Use release metadata and a closed shape discriminator for unchanged formats that have
no version on the wire. The stored record's new version is explicit. For an event,
the catalog binds the store, kind and existing unambiguous shape to its schema revision.
A new incompatible shape needs an authenticated discriminator, normally a new kind or a
version **inside** the hashed payload, with readers deployed first. Reject ambiguous
matches. Never pick the permissive member of a union. The old registry used
`agent.published` and `agent.yanked` for private records before its log bridge. Validate
those separately from the exact public statements of `hub/publications.py` after the
bridge, using its checked boundary and source rows. Leave those public fields and
[the log format](../spec/log.md) intact. Neither the unhashed `writer` column nor a
caller-supplied release string is evidence of a schema.

For a published API, the new service must accept all previously valid requests and
return only responses a previous consumer can accept. For agent requests Mendari is
the producer. Require the reverse combination too where mixed versions are supported.
Read every older persisted shape. Within a shared writer mark, each reader must also
read everything the other writes. Do not assume all clients ignore extra properties.
Reject a change of meaning under a stable shape, including a weakened authorization
check. Normalize only documented presentation noise. An unproved change to a constraint,
reference or union fails closed until the comparison understands it or a separately
versioned contract coexists with the old one. Retain recorded counterexamples. A known
breaking change cannot be waived by updating the baseline.

### Layout and writer compatibility are separate

Extend [ADR-0028](ADR-0028-an-older-writer-is-refused-by-the-database.md) with a
**layout revision** in each store's own metadata. Keep `settings.schema` and
`hub_meta.schema` as the writer marks. The chain triggers still compare for equality,
including rejecting NULL. No range of writer numbers and no bypass for the upgrader.

| Stage | Database and allowed writers | Reversal |
|---|---|---|
| Bridge | Ship readers, tests and explicit migration commands first. No new data emitted. An absent `layout` means the verified baseline catalog for that mark. | Return to the preceding binary with the same mark. |
| Expand | `mendari migrate --expand` adds the next catalog's nullable or defaulted columns, tables and indexes in a named transaction. Atomically set `layout`. Keep the old writer mark, trigger, data semantics and required fields. | Run the predecessor on the expanded layout. Leave the additions in place. |
| Populate | Write both representations atomically **only** while the old is authoritative and old readers tolerate both. Backfill by key in bounded resumable batches. Catch up old writers' changes and prove parity after draining them. | Disable the new read path. Keep both representations. |
| Activate | Freeze ingress and background writers, drain, obtain an independently restorable point, validate both stores and the active catalog. The named migration installs the new equality trigger and mark in one transaction per store before new-only writes. | Keep a tested forward repair. Restore across an incompatible mark only under the rules below. |
| Contract | A later release may drop an unused representation only with the predecessor proof below, no old clients depending on it, parity, a tested rollback target and a verified archive. | Preserve the recovery image and readers for every retained backup. No destructive down migration. |

Use a per-store, versioned layout manifest with a canonical catalog digest, allowed
writer mark, predecessor, additions, optional backfill and activation prerequisites.
A plain open checks the metadata and required catalog in its existing opening read.
A future or inconsistent layout is refused unless it is a verified additive extension
that the bridge explicitly tolerates. Do not interpret a missing layout row alongside
partial new objects as baseline. On an existing store `_missing` must never eagerly
create expansion objects or repair missing protected ones. An empty database still
gets the current complete schema. `--check` inspects **both** stores without writing,
including when writer marks match. Report planned steps as versioned data to the site
script. `MENDARI_MIGRATE=on` must not initiate a contract, an external cutover or a
writer activation that needs a drain.

Pin additions in a separate layout manifest and extend the catalog test to project the
original pin and check all additions exactly. Keep released pins immutable. New document
keys, event kinds and semantic changes still raise the relevant writer mark. Additive
DDL under the same mark is the only relaxation, conditional on the predecessor tests.
A dependent backfill may never change an old canonical record, event, hash, nonce,
checkpoint or receipt. Existing `_open_schema` computes missing relations from the
**pre-migration** catalog. Keep the add-only assertion in `tests/test_migrate.py`.
A real contract needs a distinct offline path that validates the post-DDL catalog and
restarts every reader. Reject arbitrary drops and renames in the general migration path.
Exercise that path on an expendable test column. There is no reason to drop a production
column in E6.

The provisional changes are engine `/6` for the first replay writer, then engine `/7`
and registry `/5` for recovery enforcement. The registry stays at `/4` for replay alone.
Engine `/6` holds the record's change and, beside it, only catalog objects that 0.5.2 already
recognizes: the predecessor compares the whole catalog exactly and refuses any other, even a
nullable column, and its own suite must pass on the expanded layout.
The recovery expansion can be rehearsed at `/6` and `/4` with the tables dormant. Rebase
these numbers on the latest shipped marks before cutting each release. Never reclaim a
number after it ships. Keep the E5 bridge, first rows and registry `AfterDDL` attestation
exactly once when upgrading from an older mark.

### Before the first writer change

Before the first `/6` writer, ship layout recognition and the activation controller
in a compatible release. Include immutable runtime manifests in both distributions
and test them against independent pins. Census each actual catalog before any
repair or DDL, even when the stored mark is unchanged. Verify both stores, their
roles and all layout constraints. An engine and registry sharing a database each
report their readiness. Require a durable stop of old traffic, workers, signers
and schedules, a verified backup, a dry run and an explicit activation step.
A partial activation blocks both stores. No process writes a new record until
both catalogs are ready for this generation. Before activation, rehearse both
a safe return and the refusal to roll back after the first incompatible write.
A registry upgrade never repeats the opening attestations behind the E5 bridge.

### Proof and rollback

Run the previous release tag's actual test suite with that release's code and dependencies
on the candidate's **expanded physical schema**, before incompatible activation or
removal. A release that changes only the writer protocol still runs the test on that
unchanged layout. Ship the fixture hook with the bridge so that tests can request a
genuinely pre-expanded store on SQLite and Postgres. Record the catalog each test saw.
Tests whose purpose is to create an empty database, inspect an old pin or migrate a
historical layout must still run on precisely those fixtures. Publish the collection,
the named exceptions and coverage of the expanded layout. A passing subset, a run on
fresh predecessor databases or the existing wheel smoke tests cannot close statement 8.
If the predecessor lacks the harness, ship the bridge first and leave removal disabled.

Separately keep the older-release job. Real old engines, servers and registries write
both ways in a shared generation. Older marks cannot open a migrated database or commit
a chained transaction through a migration. Exercise both warm and cold instances.
The trigger only fences chained writes. Freeze schedules, monitor, signers, loaders,
reservations, token issuers, unchained workers and direct CLI writers as well. Revoke
the old deployment's database access and drain or terminate its sessions before a
protected activation. On SQLite require exclusive ownership and stopped processes.
Readiness must check both stores where mounted and the recovery interlock. Partial
migration leaves the deployment isolated until a rerun completes the remaining store.
A newer engine may not serve with an older registry by accident.

Rehearse every release by digest. First switch binaries both ways without data loss
within a writer generation. Then exercise a failed cutover at each durable boundary.
For a crossed mark, first prove that an ordinary rollback refuses **before** changing
configuration or data. A restore to a prior image is permitted only onto a separate
verified target it understands, with the same recovery protections and reconciliation
as a disaster restore. A legacy image that ignores the journal, tombstones or the
release interlock cannot serve after protected writes. Test the previous image on the
quiesced pre-upgrade copy in isolation and prove the production path refuses. Rehearse
a forward repair on the current store. Report this boundary as forward-only. Never
lower the mark by hand or direct a hosted instant rollback at an incompatible database.

## 3. Recovering without reviving a permission

### The failure to design for

Take a backup with a sealed input, a pending review, a live key and an unstarted
action. Erase the input, revoke the key, set a hold and start a different, permitted
irreversible action. The target accepts it and the runner loses its response. Destroy
the database, its local backup folder and the running processes. The restored database
can pass a full hash check while every dangerous fact above is absent.

Today's `deploy/site/jobs.sh` keeps a nightly logical dump and a log export on the
machine. `mendari-site restore` verifies a copy, swaps, migrates, reopens the engine
log, holds automation, ends sessions and asks a person to repeat later changes from
the old database. `tests/test_restore.py` already checks a signed checkpoint.
The [incident runbook](../operations/incident-runbook.md) explains why these steps
matter. The new path must work with **no incident database**. Recovery has three inputs.

| Input | Purpose and trust boundary |
|---|---|
| Encrypted database backup plus continuous history | Recover a consistent prefix. This is the only stream carrying database contents. Use short, bounded backup retention and separate restore keys. |
| Private recovery journal outside the application database and its host | Prove which restrictions, destructions and spent operations must survive a missing suffix. Keep only typed instructions, opaque identifiers and commitments. |
| External signed checkpoints, E5 exports, trust roots and configuration history | Validate both chains, their prefixes and keys, identify the restored generation and prevent reusing an origin. Neither an export nor a signature supplies lost application data. |

Neon remains the hosted application database. The owner selected AWS S3 Object Lock
in a separate account for the E5 hosted archive. Keep its public proofs and private
bundles, six-year compliance policy and credentials separate from **both** E6 stores.
Use a separate private locked repository for the hosted journal. Never write a database
dump, WAL, sealed text, event payloads, secrets or E6 journal objects into the public
log or the long-lived log archive. A site uses a second host under a separate custodian.
A different directory or volume on the same host is insufficient.

### Serving and recovery ownership

The independent keeper starts each enrolled generation in `closed`. Its durable
state names one owner, one mode, a monotone fencing token and a lease expiry on
its own clock. The keeper serializes ownership and consumption. In `serving`
one authorized coordinator may delegate individual operations to instances.
A renewal extends that same owner's expiry only before it expires. A takeover,
a change of mode or a return to service consumes a new token. Expiry, loss of
quorum or loss of the grant closes positive authority. Workers cannot renew or
transfer a controller lease. Acquire exclusive `recovering` ownership before
fencing the failed generation. The former owner and its permits must be
ineffective at every receiver before the first recovery mutation.

A stable operation digest binds the original generation, request identity and
immutable intent. A separate signed authorization envelope binds its digest,
the current generation, lease token, expiry, receiver and a single-use nonce.
Refreshing this envelope never allocates another operation. The receiver checks
and consumes the permit atomically with the operation, recording its result or
uncertainty. A lost response permits a read of that result only. A receiver
that cannot consume the permit atomically needs a serializing, durable gateway
and target-side deduplication. With neither, protected execution stays disabled.

Hold the recovery lease until every recovery result and new generation's cut
is independently committed. Hand back under a fresh `serving` token only after
verifying the new receipts, routing and operators' authority. Revoke recovery
credentials and require positive acknowledgements from each receiver. Keep
automation and release interlocks engaged at handback. A later explicit grant
may lift them. A failed handback returns to `closed` and proves no release.

### A durable intent precedes what it protects

Use a small independent append service with a storage adapter for a site's remote
repository and one for private S3. Its signer and append credentials are separate
from application, backup and E5 keys. A local outbox alone loses the last transaction
with the database. A post-commit remote copy alone leaves a window even if the HTTP
answer is delayed. A distributed transaction over a database lock and an object store
would break [ADR-0038](ADR-0038-one-statement-under-the-chains-lock.md).

1. **Enrol.** With all writers stopped, pin a random deployment id, both store identities,
   a new generation, trust roots, HMAC key versions, active recovery policy and an
   independently verified starting backup. Record the generation outside the database
   and in each store under the new writer fence. Once enrolled, missing settings,
   an old generation, missing credentials or a stale archive block protected work.
   A database restored from before enrolment may not opt itself out. A legacy backup
   without a trusted starting point is for isolated investigation only.
2. **Prepare.** Authenticate, scope and validate before reserving. Allocate a stable
   operation id outside retries. After any needed non-locking read, append a typed
   `intent` with all facts needed to apply the **restrictive** interpretation if this
   is the last surviving entry. Receive a verified durable position **before** the
   database mutation or exposure it protects. Store method, CLI, scheduled job, hosted
   handler and registry go through one inventory of protected operations. No direct
   store call may bypass the prerequisite. Recheck authority and the subject under the
   existing transaction rules. A changed set of targets needs a new preparation.
3. **Commit.** In the same guarded write as the affected rows and their events, insert
   a unique `recovery_ops` or `hub_recovery_ops` row binding the operation, generation, fencing token,
   position, intent digest, target tags and resulting event hash or typed state digest.
   Use the same generation and reservation guards as the effect. Insert no witness for
   a fenced claimant. Resolve a cut commit by reading this row and its evidence before
   any retry. The row is a local witness, never the independent journal.
4. **Confirm.** Outside the transaction append an idempotent `committed` result with
   the witness and actual event hash where chained. A bounded worker finishes
   confirmations lost to a crash. Require external confirmation before returning a new start permission,
   release capability, or success on a destructive operation. Hold and revoke take
   effect locally at commit even while confirmation is pending. After an uncertain
   commit return a committed-or-unknown status with the operation id and no permission,
   never an invitation to resubmit unkeyed work. A retry must consult the witness.
   A terminal receipt is confirmed only from committed evidence. A failure to confirm
   a receipt leaves a spent start with an unknown outcome.
5. **Recover conservatively.** A prepared operation lacking a provable resolution
   still denies, erases or consumes. An ambiguous start **cannot** authorize a call.
   Close a proven abort only after fencing the attempt so a paused writer cannot
   commit later. Until then keep the intent. A spurious restriction can require
   reauthorization. An ambiguous erasure can destroy additional data on a restored
   copy. Count both costs. No positive grant, hold lift, unwithdrawal, delivery or
   successful effect can be inferred from an intent.

A timeout never means absence. Reserve capacity for stops independently of the normal
queue, within `HOLD_TRIES_S`. If the independent journal cannot prepare a stop, trip
a local durable emergency interlock immediately and retry the protected stop within
its bound. The latch protects only the process or host that received the failure.
All positive authority in this profile requires a current, single-operation
permit from the independent keeper, validated at the point of release by the
target or enforcing gateway. No reusable local permit authorizes a later operation.
The keeper serializes stops and permits. A permit issued just before a partition
is already in flight. Report its bounded delivery window. A partitioned worker
unable to obtain or validate a permit cannot release anything. A failed stop
that never reached the keeper cannot protect other partitions. Return failure
and require the independent emergency control path. A deployment that cannot
enforce this at every release boundary cannot enrol. Return an explicit failure if it cannot be protected. Never
acknowledge a durable named hold or erase on the strength of that local latch alone.
With the database unreachable, deny work at ingress too. Restores always start under a
fresh interlock, even if the old latch was lost. An archive fault must not keep a caller
waiting under the chain lock, consume a model slot indefinitely or turn a failed hold
into an apparent success. This makes availability of the keeper a real operating cost.

### Journal format, cuts and completeness

`mendari.recovery-journal/1` uses canonical, length-bounded entries. The signed batch
binds the format, deployment, store scope, generation, controller fencing token, lane, first index, count,
predecessor digest, ordered entries and key epoch. Each entry has a type, stable random
operation id and a closed payload for that type. Use service-issued ids or domain-
separated HMAC tags over framed scope and subject, with a key independent of input
hash rotation. Preserve matching across rotations for the full restore horizon.
No patient data, arguments, hashes of unkeyed low-entropy values, names, free-text
reasons, final labels, raw idempotency keys, bearer secrets or credentials. Use a
different key for authenticated encryption of private objects. Follow
[ADR-0035](ADR-0035-signatures-ready-for-a-post-quantum-algorithm.md) for signatures
from the first version. Pin the root outside the database, require every algorithm
in the trusted entry, bind introductions to the previous entry and position, reserve
space for the second signature and reject removal, substitution and downgrade.

Use two fixed lanes per deployment, ordinary and emergency. Order within a lane is
journal order. Order between database changes is chain order **within each store**.
Never sort by a client's time, assume consecutive event sequence numbers, or infer
a cross-store order from the order an uploader finished. Reconciliation takes the
union of restrictions. A confirmation references exactly one intent in its lane.

- Append batches of at most 256 entries, 8 KiB per entry, 256 KiB in all including
  signatures. Flush after at most 10 ms in the queue, immediately for emergency work.
  Bound each network attempt to 2 s and the ordinary operation to 5 s or its remaining
  deadline, whichever is shorter. Retry the same id and bytes. Subdivide large purges
  into stable pages before taking the lock. Check memory, saturation, lag, durable
  writes per decision and cost before enabling protection.
- Each batch has one immutable successor slot derived from its predecessor, including
  a distinguished start for each lane. Use create-only conditional publication. On
  conflict or lost acknowledgement verify the existing bytes or follow the winner.
  A matching operation id with different intent is an error. A retry across batches
  has one logical result. A site's receiver syncs bytes and directory metadata before
  acknowledging. S3 must return a verified object version, checksum and locked
  retention under the expected account and prefix. Deny delete, overwrite and policy
  changes to the writer. A mutable pointer or a listing alone never proves freshness.
- For a restore, fence ingress, old processes and their credentials. Append an
  irreversible `seal` as the next successor in **each** lane. An append racing it is
  either included before the seal or refused. A stale view cannot create a seal over
  an occupied slot. Confirm against the independent custodian's current generation
  and high-water marks. Verify the independent indexed snapshot and all signatures,
  links, versions and counts in both bounded suffixes through their seals. No new intent is accepted under a sealed generation. Never treat a missing
  tail, an unreachable custodian, a stale pointer, or an unsigned, truncated or
  divergent history as empty. Recovery itself has a separate fenced run id.
- Bind a backup manifest to deployment, generation, store marks and layouts, database
  identity and restore coordinate, chain heads, externally trusted checkpoints, E5
  origins and heads, artifact digests and key references. Include both journal cuts
  and every unresolved operation crossing them. A preparation before the backup
  can commit after it. Reconcile by matching operation witnesses **inside the
  recovered snapshot**, never just by replaying entries with a later time or index.
  The timed recovery path uses the authenticated snapshot and its bounded suffix
  only. Run a full generation fold independently at commissioning and in drills,
  never as a substitute for missing recovery evidence. Seal a signed snapshot
  of all outstanding denials, erasures, effects and open intents, prove equivalence
  on the oldest restorable backup, and retain the suffix and all older required keys.
  Carry those facts into the next generation so a second restore cannot forget them.

Retain a journal prefix or its complete verified replacement for as long as any
recoverable copy can predate it, and longer for unresolved effects. Exclude expired
or untracked copies from recovery. Purging a live value does not remove it from
historical backups. Enforce backup expiry and destruction of obsolete keys separately.
The external service is trusted for durable, fresh, non-equivocating appends. Losing
it and the database together is outside the recovery claim.

### Which changes must survive

Keep an executable inventory from the actual stores, the route table and the outbound
call inventory in [Effects](../security/effects.md). Classify every chained kind and
every mutating path outside the chains. A new path without a classification fails CI.

| Protected fact | What recovery does on a missing or earlier row |
|---|---|
| Input erased or purged, note erased, written items erased or round closed | Delete the restored sealed input **and evidence**. Clear note body and salt. Clear written bodies and contexts. Journal actual affected ids or a fixed evaluated cutoff and scope before a batch. `written.erased` names a round and a count, insufficient to select the items. Re-run current retention. Keep tombstones for absent rows. |
| Key revoked, rotated or shortened, client revoked or its key set replaced, roles narrowed, membership removed, invitation spent or revoked | Revoke the restored credential, cap expiry, intersect permissions or disable the membership, and invalidate invitations. Never reinstall old secrets, infer a grant or restore an earlier key set. Apply to registry, publisher, site and author credentials as well. Block re-bootstrap of the first administrator. |
| Ended sessions, one-time assertions, tokens and external credentials | End all sign-ins, pending flows and launches. Invalidate OAuth tokens separately. Preserve or extend replay denials for SMART and CDS claims, site nonces and used tickets. Verify current identity-provider, claims, connection and credential configuration outside the backup. Missing proof disables that route. |
| Holds, revoked risk and registry approvals, recalled or withdrawn versions, promotions retired, connections cleared, keys retired | Reinstate holds at their original scope, or a stricter scope if absent. Apply revocation and expiry, disable the obsolete connection and promotion, block the withdrawn digest and version from serving, pulling and republishing. Check every key version against the external revocation list before opening anything. |
| Reviews and text or action releases and denials | Fence the decision against a second resolution or release. Keep closed or withheld material inaccessible. If the verdict or reviewed row is missing, quarantine the decision and its dependent workflow steps. Never fabricate a label, reviewer, output or approval. |
| Keyed request, proposal, start, receipt and delivery | Preserve spent operation and action identities across restore and rotation. Reject a retry whose result was lost or erased. Never advance a partial job, run an effect, send a notification, issue a token or replay a model call as part of recovery. |

Use the existing scoped mutations and genuine recovery events. Append new evidence under
a fixed recovery actor and reason, with a reference to the intent. Preserve the old bytes.
When a row is missing or its original mutation cannot be reconstructed safely, store a
scoped denial checked on use, including future recreation of that subject. Do not add
a fake `action.started` or a guessed `review.resolved`. A lost hold lift or new grant can
leave access more restricted until independently reauthorized. A resolved restriction
already included in a verified prefix is not applied twice.

### Durable proposal identity and settlement

An action UUID, request key or the current input hash alone cannot identify a
previously spent natural proposal. A restore before a request-time proposal can
allocate a different UUID. Rotation of the input hash key also changes
`arguments_hash`. Before assigning an externally usable action identity, reserve an
independent HMAC-SHA256 tag over length-framed fields in this order. Use a
`mendari.recovery-proposal/1` label, the persistent deployment id, organization,
decision id, original declared action name and the exact canonical argument bytes.
The keeper retains the tag and its key epoch only. It never receives the arguments.
The deployment holds this key separately from the signing and input-hash keys.
The tag deliberately omits generation, runner, attempt, request key and action id.

A paid decision may generate provisional ids under its already protected decision
intent before its proposals are known. A provisional id cannot be disclosed,
approved, released, replayed as authority or used to contact a target. Persist the
paid decision, costs and provisional ids even if the keeper is unavailable. A
subsequent, independently confirmed binding binds the immutable proposal tag to
that provisional id and the original operation. Only that binding can make it
usable, and a fresh stop check still precedes release. A missing epoch or
unprovable binding quarantines the entire affected decision. Never mint an
alternative id to clear that condition.

Atomically check and reserve against every retained tag epoch before making any
proposal usable. At start, atomically claim the natural identity across all its epochs
and bind the decision, action id, approved runner and stable start id. Serialize
competitors for that identity. The independent denial survives every recovery,
lift of the release interlock and local expiry. Retain the comparison keys until
the last applicable restore and retry horizon has ended. A missing epoch, an
unrecoverable argument set, or a pre-enrolment spent start without an unambiguous
binding quarantines all matching proposals. A known identity never obtains new
authority from changing keys or callers. Unrelated new decisions still require
target-side deduplication by the receiving system's business identity.

Ordinary E4 receipts require the original decision and start. If either is missing,
use a recovery-only `settlement` in the independent journal. Require a proven
commit of the original start under its original generation. A preparation
alone is permanently spent with unknown outcome and cannot be settled. Append
the settlement under current authority while binding the original generation,
its witness and the start digest. A compare-and-set on the independent start
record moves only a proven, unresolved start to a terminal state. Every ordinary
E4 receipt consults the same record before committing, even if the local start
survived but the local receipt did not. A surviving terminal result prevails. Authenticate the
currently authorized original runner, bind its identity to the witnessed start,
natural tag, original scope and intent digest, and require a signed terminal
attestation with an opaque evidence commitment. Only an identical duplicate
is idempotent. Conflicting evidence leaves a dispute under permanent denial.
A revoked, substituted or unverifiable runner cannot settle the start. Retain
verified terminal evidence through a second recovery without manufacturing the
original decision, start, or a new permission. An unknown outcome remains spent.

### The effect boundary

`Client.run_action` treats a successful start response as authority to call the
runner's function, with `effect_key=action_id`. A replayed `200` from the middleware
can reach it without executing the route. A global automation hold alone leaves human
releases and some `with_decision` actions possible. Recovery therefore needs a separate
**release interlock**, covering original replies, repeated asks, token minting, review,
execution starts and keyed response replays, even with release tokens off.

- Register the scope and stable keyed operation tag before work that could cross a
  restore. Include organization, principal and key as in E4, and bind the operation
  and fingerprint separately. Protect parts, generations and ids through their retry
  lifetime. Compute the independent lookup tag from the original key using the
  recovery key so input-key rotation cannot create a fresh identity. Never expose
  raw keys or cache an answer. Treat lost reservations as quarantined. A confirmed
  surviving decision may use E4's normal content rules. Missing results yield a
  permanent refusal within that key's life. An expired or fresh key has no such
  identity guarantee.
- Reserve a decision's journal identity and admission credit before any provider
  runs. Cover every proposed action under that decision id, including an action
  unknown at reservation time. Store its final action ids in the transaction witness.
  If the keeper fails after the decision is paid for, still record it under its
  preparation. Suppress release authority until confirmed. A caller that could
  mistake a tokenless answer for authority gets the existing failure for partially
  completed work without `Retry-After`. A versioned client can negotiate a pending
  status and a lookup by operation id. Require this support for protected runners.
  Keep the original E5 commitment and never claim a partial reply opens it.
- Journal release-capable decisions and asks before their releasing transaction,
  including offline actions, and journal the scope, decision, action, runner tag and
  proposed start id before a `contact` or `order` start. Check the spent-action index
  in the same opening read as the stops. No second start under a different key, no
  reissuance on the old one after recovery. An authenticated caller gets a typed
  `409` for a spent or uncertain start, never a new permission. Check before
  `_Keyed._replay` as well as in the store. A mismatched caller learns nothing.
- Preserve confirmed `done` or `failed`. A prepared start, missing receipt, lost
  acknowledgement or `unknown` is spent and unresolved. Only a verified terminal
  report from the original authorized runner may settle uncertainty. Use the recovery-only settlement above when the E4 rows are missing.
  Preserve the denial even if the decision itself was lost. A receiver that can
  deduplicate or answer a read-only status query by stable business identity can
  settle the external result. Otherwise report unknown. No blind resubmission.
- Stop every runner and isolate target egress at cutover. Previously issued offline
  capabilities cannot be recalled by restoring a database. Wait out the configured
  validity and skew (at most 65 seconds for E4 tokens) after the last possible
  issuance. Require runner fencing and target deduplication even with tokens off.
  A previously authorized process might already have acted. No claim of exactly-once
  delivery at a third party, especially under a new operation id.

### The restore state machine

One command, `mendari recover --plan FILE`, drives the following stages. The plan is
a validated local deployment configuration with references to protected credentials,
never a script or a command embedded in backup data. The site wrapper is
`mendari-site recover`. The hosted runner lives outside the application and its database.
An independent, durable record of each stage pins the run, generation, image digests,
target and cuts. A restart reads back the result before repeating a step. No untrusted
path, host, SQL, command or environment is taken from a journal entry.

Before any disruptive operation the keeper atomically issues an exclusive,
expiring controller lease with a strictly increasing fencing token, including
takeovers of the same generation. Bind that token to every journal append and
seal, recovery witness and write, new origin reservation, signer operation,
traffic change, egress change and irreversible resource operation. Each receiver
validates current ownership atomically with its own operation and persists the
highest accepted token. A process-local check before sending is insufficient.
Use independently enforced fencing or a serializing gateway that waits for
outstanding operations to settle before takeover. With no receiver-side
enforcement, the operation is unsupported. Stop on loss of keeper access.
After takeover, reconcile the prior operation's durable result before retry.

1. **Fence.** Isolate the old deployment from traffic, workers, signers, automatic
   migration, crons, clients and targets. Prove the old database writer and signing
   credentials cannot serve a stale instance. Under that lease,
   seal the lanes and enforce the interlock outside the restored database. A new
   lease holder fences its predecessor. Failure leaves the deployment isolated.
2. **Stage.** Fetch and verify the independent manifest and every required object.
   Recover into a fresh, private database, volume or Neon branch with no application
   role attached. Keep the incident copy quarantined if it exists. Start no server,
   provider, delivery job or signer on the restored image. Inspect both catalogs
   and verify the original full chains, stop order, stored records, founding trust
   roots, external signed checkpoints at or before the cut and E5 prefix consistency.
   Compare the exact recovery coordinate and per-store heads. A later authentic
   head can prove a lost suffix. A fork, a missing required prefix or selection of a
   convenient earlier anchor is fatal. Retain later evidence separately.
3. **Hold.** Use a supported recovery image. Run explicit forward migrations under
   isolation where necessary, then install a fresh all-organization, all-agent hold
   (`org=NULL`), end sessions and revoke active token access. No public connection is
   permitted even between these operations. The independent interlock covers them.
   Verify current PHI protection, identity settings, key epochs, expiry and retention.
   Recovery cannot resurrect a retired decryption key. Irrecoverable protected content
   stays inaccessible or is erased under the disposition recorded in the journal.
4. **Reconcile.** Compare the snapshot witnesses with the complete trusted journal.
   Apply restrictive changes in bounded, idempotent transactions under the hold.
   Key each application by source generation, operation and part and commit its
   evidence and completion together. Repeating a page after a cut changes nothing.
   After sealing, the controller alone appends recovery operations to a fresh
   generation in recovery mode, bound to both seals and the run id. No ordinary
   writer may use that generation before cutover. A replacement controller
   must verify this partial history too.
   Retain the denials and unresolved register through the next backup. Verify the
   restored state against an independent projection of required restrictions. No
   synthetic reconstruction of missing decisions or silent resurrection of a review.
5. **Open fresh logs.** Never sign a second history under an old origin. Archive each
   old export and trust state. Use the engine's `reopen_log` with a newly reserved
   origin, bridge and `log.reopened`, recording the new name outside the database
   before signing. Implement a separate registry reopen. Preserve the original
   registry `/4` bridge sequence that distinguishes private source events from
   public statements. Rebuild the new origin's leaves from that boundary, with fresh
   nonces and new trust history, checking sources, withdrawals and recalls. Never
   rerun the initial `_attest` over public events or append a duplicate publication.
   For a version present in the restored prefix, match the journal's version and
   digest tags to its checked row. Apply a missing deletion using `RegistryStore.delete`
   or a missing recall by a fresh `recall_as_registry` with a fixed recovery reason.
   The resulting source row and, when listed, its one public withdrawal are new
   evidence. Never impersonate the original publisher. Absence of a required signing
   authority or an unprovable source leaves the version quarantined. If a lost
   public withdrawal cannot be represented and proven, keep the registry and
   dependent pulls closed. A locally denied version alone cannot satisfy a remote
   client's recalled-set check.
6. **Verify and cut over.** Recheck full chains, order, access, erasure, effects and
   holds, sign a fresh checkpoint tied to this recovery run and verify new heads and
   exports externally. The existing daily checkpoint might already exist for today.
   Do not overwrite it or count it as fresh. Bind the new heads and generations in
   the signed recovery manifest. Verify with both E5 verifiers. Preserve client
   pins and fork evidence. Require explicit trust in the new origins from the
   independent deployment configuration. Never silently clear a client or weaken a
   pinned registry check. Arm the new journal and archive, prove their first durable
   writes, then switch routing atomically to the verified target.
7. **Ready under hold.** Prove a fresh authorized reader can use the restored service,
   that a local synthetic probe goes to review, and that release, replay of a start
   and access by every revoked identity fail. Only this state counts as recovered.
   A deployment configured with a registry also needs a valid signed pull of a
   permitted fixture and refusal of the withdrawal. The hold and release interlock
   remain. A separate audited incident decision may resume automation after the
   cause is understood. No human step is required to reach readiness under hold.

If interrupted, resume the same run with the same protected target, origin reservations
and operation witnesses. A partial swap, changed plan, missing journal key, broken
anchor, live old writer or failed probe cannot bring the old service back up automatically.
A second independent restore takes a new generation. A same-generation retry cannot
publish two origins or sign over a truncated history.

### Continuous archival and measured objectives

**One-machine site.** Keep the daily `pg_dump` for portability. Add a verified physical
base backup on enrolment, at least daily and before a writer cutover, plus continuous
archiving of completed PostgreSQL WAL segments and timeline history. Use the matching
Postgres major, data checksums, `pg_basebackup` and `pg_verifybackup`. Configure
`archive_mode`, a bounded uploader as `archive_command`, and `archive_timeout=30s`.
A segment succeeds only after the independent repository verifies its durable bytes
and digest. A local spool never counts. Duplicate names must have identical bytes.
Verify system identity, timelines, the base manifest and a gap-free path through the
claimed restore point, including the end of the base backup. Restore-test a real
base plus WAL. A directory listing and `pg_restore --list` are insufficient.

Monitor oldest unarchived commit, remote acknowledged log position, disk headroom,
upload failures and age of the last recoverable base independently of the application.
Advance a small committed heartbeat during idle periods. The segment interval alone
cannot bound a backed-up queue. Alert at half the time budget. Refuse new loss-bearing
work before the budget is exhausted, reserving for in-flight decisions, upload lag,
clock uncertainty and a failed probe. Preserve stop capacity. Keep an older good base
and every required segment until a successor verifies and retention permits removal.
Use the site's 14-day default for ordinary protected copies, configurable by policy.
Treat retained upgrade copies as additional restore horizons, never as an exception
to reconciliation. Archive configuration, pinned images, agent artifacts and trust
state off-machine separately, with key access recoverable outside the failed host.

**Hosted.** Keep Neon history as the continuous database source. An independent
controller samples the recoverable range and verifies a recent cut by creating an
isolated branch and checking a known committed heartbeat and both heads. Require
the configured history window, branch capability, direct restore connection,
deployment fencing, role separation and cutover to be proven on a disposable project.
Maintain encrypted logical exports off the application account for investigation and
fallback, with separate retention. Loss of the entire history service is a separate
failure case, with no point-in-time objective until measured. E5's S3 archive and a
Vercel schedule for signing heads cannot serve as a recovery clock. Do not depend on
a web request or an in-process timer to run the controller.

**Other forms.** A protected SQLite test profile uses the online backup API at least
once a minute to independent storage and validates each completed snapshot. Restore to
a fresh path, preserving the incident database, `-wal` and `-shm` together. Local
scratch SQLite without a keeper has no durability promise. Operators of the on-premise
and Kubernetes templates supply the independent repository and fencing adapters and
run the same drill before advertising the site's bounds.

These are **proposed acceptance ceilings**, not measurements or service guarantees.
A full replay of an unbounded journal is outside this budget. At ten decisions
per second, fourteen days of preparations and confirmations alone give 24,192,000
entries. Even with no other traffic, a 100 Mbit/s link over 15 minutes allows
only 465 bytes per entry. The keeper periodically seals an authenticated,
indexed recovery snapshot at a contiguous cut in both lanes. Include every
unexpired denial, spending record, settlement, unresolved intent, erasure,
protected operation identity and active key epoch. Retain the original history
under its retention policy. Compare the snapshot with a full fold in the drill.
Verify the checkpoint signature, lane roots, cut and index digests independently
before using it, and replay the entire suffix. Detect gaps, rollback and omission.

Before enrolment bound snapshot bytes and cardinality, open intents, retained
denials, spent starts, settlements and retained key epochs. Enforce each bound
at admission including projected growth before the next cut. Measure the
maximum suffix in entries and bytes, transfer,
decryption, reconciliation throughput, database restore and full verification
time, memory for records and key indexes, plus cutover and probe time. Budget
these together. Enforce those ceilings at admission, including in-flight credits,
and report the period as unprotected on overrun. Measure the full audit verifier's
peak memory separately from log verification. No stated objective applies before
the complete drill at those limits.

Use a reproducible first profile with a 1 GiB or smaller seeded database, 100,000
events, two organizations, sustained 10 admitted synthetic decisions per second, a
pre-provisioned empty recovery host and at least 100 Mbit/s to the repository. Include
both quiet and busy segments and separately report larger shapes. Publish the exact
shape and restore window beside each result.

| Protected deployment | Missing acknowledged decision window | Missing acknowledged decisions at this load | Failure to ready under hold |
|---|---:|---:|---:|
| Site Postgres, complete host loss | 120 s | 1,200 | 15 min |
| Hosted Neon, primary branch loss within retained history | 300 s | 3,000 | 30 min |
| SQLite with remote snapshots, file and host loss | 180 s | 1,800 | 10 min |

The count budget limits a surge even when its time window is short. Use durable
admission credits or an equivalent bound on acknowledged decisions since the last
independently proven recoverable point. Stop admission early enough to cover all
outstanding work. Refusals, latency and blocked time are reported so that refusing
everything cannot win. Size this on the actual installation. Stopping new writes
cannot make an unarchived suffix durable during an extended archive outage. Mark
that interval unprotected and count a missed objective if disaster strikes then.
No target is passed by relaxing a limit after seeing a drill.

Measure with a witness outside the failed system. It records the UUID, acknowledgement
time and digest of each successful decision and the expected restrictions. Count the
set difference after recovery. Report unacknowledged commits and duplicates separately.
Time loss runs from the oldest missing acknowledgement to failure, zero if none.
Also measure the age of the newest contiguous verified restore point at failure, using
heartbeats even when no decision was lost. Both times must pass. Recovery time runs
from fault injection through detection, fencing, restore, reconciliation, re-verification,
new archival evidence and successful routed probes under hold. No excluded start-up
interval. Report time to manual release separately if one occurs. Every drill requires
zero restored access for revoked identities, zero recovered erased values available
to readers, zero missed holds, zero repeated irreversible effects and zero manual steps.

## Consequences and alternatives

- The replay addition costs CPU and record bytes on every evaluated decision. It must
  add no database trip or statement under the chain lock. A second implementation of
  policy would make a comparison against the live engine meaningless. Full manifest
  snapshots would retain unnecessary text and expose parsers and configuration.
- Expansion costs an extra release boundary and temporarily more storage. It trades
  that for a tested window for going back. A mark-only edit cannot fence an already
  running writer. A database trigger alone cannot stop an old scheduled delivery.
- Protected operation latency includes durable remote preparation and confirmation.
  Measure it on its own and through the full route. A separate keeper, backup capacity,
  storage versions, keys, bandwidth and drills cost money. Record the marginal cost
  and automation availability per deployment. The one-machine install without an
  independent destination must say it is unprotected.
- Never close a statement using planned tests, a mock cloud, a green liveness probe
  or a projected restore time. Publish measured coverage and the remaining gap.
  A real hosted drill and provisioning of retention-locked storage need independently
  authorized disposable infrastructure, costs, roles and retention. Multi-region
  failover, the E7 key manager and broader data inventory remain separate work.
