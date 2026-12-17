# Offline policy replay

Use replay to check a policy judgment from the facts the engine used. The
reader works on a local file or standard input, or scans a store read-only.
It does not run an agent, contact a provider or authorize an action. Mendari
remains in research preview.

The current bridge reads synthetic examples of the proposed format.
Released decisions do not contain these facts. A rounded answer can fall on
the opposite side of a threshold from the original value. The reader reports
`legacy` for earlier records and makes no estimate.

## Running a check

```sh
mendari audit replay --record decision.json
mendari audit replay --record member.json --candidate
mendari audit replay --records members.jsonl --candidate
```

Use `-` for standard input. The first form accepts a canonical stored record
or a detached member, optionally followed by one LF. The plural form accepts
one member per line and numbers lines from one. It reports a malformed or
oversized line and continues at the next line. The final summary gives the
row count and counts by status. With `--candidate`, it includes `candidates`
(including `not_run` for rows that did not qualify), `policy_changes` and
`runtime_changes`. A row can contribute to both change counts. Empty input
and unreadable files exit 2 without printing a file path. A read error
partway through a stream preserves counts for the complete rows and sets
`incomplete` to true in the summary.

Protect files as decision metadata. A member omits free text, names and
arguments, but its exact scores and the sequence of applied restrictions
can still be sensitive. A full record can contain plaintext. See
[What a member reveals](#what-a-member-reveals).

### Reading the result

| Status | Meaning |
|---|---|
| `same` | The installed historical evaluator reproduced all compared fields. |
| `no_policy` | The pre-policy result agreed. The `branch` field names `refused` or `unreadable`. Rules were never invoked. |
| `changed` | At least one structural field differed. |
| `legacy` | An earlier record lacks the original operands. |
| `unavailable` | The producer explicitly reported `bounds` or `no_basis`. In a scan, also an intact record past a limit of the reader's, with evidence `envelope`. |
| `unsupported` | A required revision has no installed reader. |
| `invalid` | The document is malformed, inconsistent or outside a limit. |

Exit 0 requires agreement. Exit 1 identifies a difference. Exit 2 takes
precedence for incomplete or invalid input. An unsuccessful historical
check leaves the candidate untested. `differences` names the historical
fields that differed. With `--candidate`, `candidate_differences` compares
the installed candidate with the historical result using the recorded
arithmetic. `runtime_differences` compares that same candidate with the
running interpreter's sum. A changed mass appears as `rules[n].mass`,
even if the resulting judgment agrees. `source_profile` and
`target_profile` identify the reducers. An unclassified target is `native`.

**A detached check always reports `authenticated: false`.** A match proves
that these facts produce that judgment. To establish the origin of the facts,
verify the original record bytes against the digest committed by the decision
event and verify its inclusion under an independently held signed head. Later
action events need their own evidence. See [the log specification](log.md).

A detached check has no digest to compare, so a record past a limit reads `invalid`,
as a damaged one does. Only a scan tells the two apart.

## Scanning a store

```sh
mendari audit replay --db var/mendari.db --org ORG
mendari audit replay --db var/mendari.db --all-orgs --candidate
mendari audit replay --db var/mendari.db --org ORG --end HASH --resume POSITION
```

A scan reads one organization's decisions or, with an explicit `--all-orgs`,
every organization's. It opens the store as `mendari audit verify` does. It
writes no row, setting, mark or chained event. It opens no note or sealed input
and contacts no provider. A store an earlier release wrote, not yet migrated,
is refused with `refused: not_migrated`.

The scan selects each decision by joining its row to its `decision.created`
event. For `--org`, both the row and the event's payload must name that
organization. A decision that only one of them gives to the organization is
not listed. The summary counts it as `mismatched` and the scan exits 2. With
`--all-orgs`, a row whose organization differs from its event's is `invalid`
with evidence `organization`. The scan pins the end of the chain when it
starts, or takes the hash given with `--end`. Rows are read in chain order up
to that end, at most 128 rows or 8 MiB of records per page. Each record is
read alone in byte ranges and hashed as it is read. A record over 32 MiB is
hashed the same way and never held whole.

Before a row reaches the reader, the scan recomputes every chain link from the
start to the end and the SHA-256 of the stored bytes. The bytes must match
`record_sha256` in the decision's creation event, and the event must come
before any break in the chain. For a replayable record, the scan also checks
the decision and agent identifiers, original result columns, workflow links
and shadow state. It compares held outputs and the answer's original proposals
in order with their events up to the pinned end. The initial review state
comes from the decision's outcome. Later requests, reviews and receipts cannot
substitute for creation events.

Each referenced note must still belong to the decision, event kind and
organization. The scan checks the reference and ownership without opening
the note or verifying its content. These links survive erasure. A detached
member by itself cannot satisfy the database check. Missing or inconsistent
source evidence makes the row `invalid` with `evidence` set to `source`.
Other failure codes are `chain`, `digest`, `missing`, `order` and `organization`.
`authenticated` is relative to the pinned end. To anchor it
independently, give `--end` the head of a signed checkpoint verified with
`mendari audit verify --against`.

The reader limits a whole record to 32 MiB, a depth of 65 and 1,000,000
values, and takes no lone surrogate. Where the bytes match the chained digest
and the record is only past one of these, the row is `unavailable` with
evidence `envelope`, and authenticated. The chain holds these very bytes.
This reader cannot hold them.

To tell such a record from a malformed one, the reader goes through it to its
end, once, and keeps nothing. A record of 32 MB and 16 million values took
about 7 seconds on a laptop, in a scan or from a file. A scan holds its
database snapshot for that time. At the default request limit of 4 MiB a
record takes about a second.

Each row prints its decision UUID and the closed fields of a detached check.
The summary adds `authenticated`, the pinned `end` and the last `position`
checked. When a chain link up to the end does not hold, `broken_at` gives the
place of the first one and the scan exits 2. This is so for `--org` even when
the event is another organization's or no row follows it. Records written
before the replay member existed are `legacy`. Such a scan reports the number
of decisions without replayable facts and exits 2.

### Records from before the format

An engine that names the record's format (`record_format`) does so in every
record it writes, and the database refuses the engines before it. So a record
that does not name its format can only come before the first one that does.
One created after it, in the chain's order, is `invalid` with evidence
`order`, even if it is also malformed or past a limit of the reader's. A scan with `--org` compares only that organization's decisions.
`first_tagged` in the summary is the place of the first such record, or null.

A store that holds both kinds exits 2 on every scan. Give `--accept-legacy` to
accept the ones from before:

```sh
mendari audit replay --db var/mendari.db --all-orgs --accept-legacy
```

Their count stays in the summary. They no longer raise the exit code. The scan
still exits 2 if it replayed nothing (no `same`, `changed` or `no_policy`), or
for any `invalid`, `unsupported` or `unavailable` row.

### A scan that stops early

`--budget N` stops after N
decisions. A scan that stops early sets `incomplete`, and `stopped` says why:

- `budget`: it checked the number of decisions asked for.
- `snapshot`: the store was busy or the connection was lost.
- `database`: the database failed in a way that running again does not cure,
  such as a damaged file. `error` is the database's own code for it. Check the
  store with `mendari audit verify`.

After `budget` or `snapshot`, run the scan again with `--end`, `--resume` and
`--first-tagged` set to the reported `end`, `position` and `first_tagged`
(`none` for null):

```sh
mendari audit replay --db var/mendari.db --org ORG --end HASH --resume POSITION --first-tagged PLACE
```

The scan reads the record at `PLACE` again before it relies on it, and reports
`refused: tagged` if that record does not name its format, is of another
organization or no longer matches its digest. With `none` it can only check
the record it resumes after, so give `none` only where the stopped scan said
null. Without `--first-tagged`, or where the chain breaks before that place,
the summary says `order: not_checked` and the scan exits 2. Each run's counts cover only what that run
checked. If `position` is null, nothing was checked, so start again without
`--resume`. The end must still be in the chain and the position must come
before it, or the scan reports `refused: end` or `refused: position`.
Decisions recorded after the pinned end are not part of the scan. Exit codes
are as for files. An empty scan exits 2.

## Member format

The [JSON Schema](policy-replay.schema.json) defines the closed structures,
primitive types, nulls and codes. The additional checks below are required.
The reader accepts canonical UTF-8 JSON as emitted by
`mendari.core.canonical.canonical`. Object keys are sorted, separators have
no whitespace, and non-ASCII characters use JSON escapes. Duplicate keys,
lone surrogates, trailing bytes, nonfinite values, implicit conversions and
booleans in place of integers fail.

A replayable member names `mendari.policy-replay/1`, `mendari.policy/1`,
the engine release, the agent's SHA-256 digest, manifest revision `0.4`,
arithmetic profile and branch. No release yet persists replay inputs.

The engine release says who wrote the member and decides nothing. It is a
version a release can be tagged with (`0.6.0`, `1.0.0rc1`), at most 32
characters. Any other text is `invalid`. The format, the policy, the
arithmetic profile and the manifest revision decide whether a reader supports
the member. A later release that changes what a fact means must change
`policy` or `format`, never only its own version.

The omission variant has only `format`, `branch` equal to `unavailable`
and `code`. The proposed surrounding `mendari.decision-record/2` envelope
keeps the member under `policy_replay`. The reader checks the envelope's
fields, shared digest, outcome, priority, shadow result, rule and
recommendation presence, fallback and output states before comparison.
It cannot recover a name binding absent from the projection.

The engine keeps `policy_replay` and `record_format` in its store, under the
record's chained digest. Its API, its exports and its retried answers leave
both out, so a record read through them does not hash to the `record_sha256`
of its `decision.created` event. `mendari audit verify` and this scan hash the
stored bytes.

### What a member reveals

A member holds positions, closed codes, numbers, revisions and the agent's
digest. It holds no other identifier: not the decision's, an upstream
decision's, an approval's or an action's. It is not free of information:

- **Exact scores.** A record shows six decimals. A member keeps all 64 bits of
  every confidence, score and probability.
- **Hidden digits.** An agent's service chooses its numbers. A careless or
  hostile one could place an identifier in the digits a record does not show,
  and no erasure removes it.
- **Guessing.** Somebody who can run the same agent can compare the scores of
  a guessed input with the kept ones. Six decimals already allow some of this.
  Exact values for every label make it stronger, and they remain after the
  input is erased and its hash key is gone.

### Inputs and observations

The evaluator receives only `facts`. A positive rejection count selects
`refused` and yields BLOCK, even with an unreadable source. Otherwise a
positive unreadable count selects `unreadable` and yields ABSTAIN. Neither
path has an evaluation object. The `policy` branch requires both counts
zero and a complete evaluation object.

Question, label, rule, slot, variant and action references are zero-based.
Zero is a real reference. Null means absent. Each label is local to its
question. The primary question determines the label space of a rule's
recommendation. Preserve rule order, requirement order, the original
distribution traversal, and the order of distinct proposals. A provider
failure may accompany an answer. The checked proposal states whether the
original validation refused it or a second signal disputed it. No action
argument is required for replay.

For a full policy record, `bindings` connects ordinals to names that already
appear in the surrounding record. Its questions follow the sorted union of
the primary question, answered questions and failed questions. For each
one, sort the distinct displayed label, probability keys and any primary
recommendation. The binding lists those labels' ordinals in that order.
The output positions follow sorted written-output names. A detached member
can omit these bindings. The reader checks displayed values at six decimal
places and uses the original binary64 values for the judgment. It checks
the predecessor sequence, states, versions and direct links as well.
The root is the first upstream decision. The last upstream decision must
be a direct predecessor. A decision cannot be its own ancestor. Where
the policy ran, the recorded override and the policy facts must agree
on its presence and on the boolean `allow_auto`. A pre-policy branch
has no provider answers, provider errors or bindings.

The engine applies the same rule selection, caps, workflow and action gates
as a live decision. A shadow replay also evaluates without the shadow hold,
keeping all other restrictions. The comparator checks `observed` separately.
It checks the outcome, recommendation, priority, selected rule, fallback,
shadow outcome, initial review state, reason sequence, output states and
ordered action judgments. It never substitutes a later reviewer decision.

A reason carries `changed: true` when it lowered the outcome. Omitted
`changed` means false. Only the first restriction that lowers the outcome
can have this effect in a pass. An identical reason on a decision already
sent to review is informational. The `causes` of a hold preserve the ordered
quota, registry, operator, unavailability and shadow codes that applied.
The registry restriction on a block keeps its registry causes. These codes
carry no operator messages or identifying labels.

| Ordered reason codes | What they identify |
|---|---|
| `refused`, `unreadable` | A branch before rule evaluation |
| `rule`, `absent`, `below_review`, `auto`, `review` | Selected rule or the primary question's threshold branch |
| `unapproved_block`, `translated_block`, `limited_block`, `canned_block` | A final rule block that must go to a person |
| `recommendation` | No recommendation was available for automation |
| `label`, `provider`, `variant`, `governance`, `risk` | The label restriction, failure, first unmet requirement or risk judgment |
| `hold`, `translated`, `limit`, `canned` | Stops and input restrictions |
| `calibration_cap`, `repeat_cap`, `check_cap` | Provider restrictions in the order the engine applies them |
| `action_invalid`, `action_undeclared`, `action_composite` | A proposal that failed validation |
| `action_disabled`, `action_effect`, `action_free_text` | An action that requires a person |
| `workflow_waits`, `workflow_blocked`, `workflow_other` | A waiting, blocked or different-version predecessor |
| `workflow_waits_more`, `workflow_blocked_more`, `workflow_other_more` | The number of further predecessors in each group |

`at` identifies the relevant position or group where one applies. A rule's
position distinguishes rules even when they have the same name. When the
live evaluator renders the same reason twice and keeps the first, replay
uses the first cause. In particular, `prefix` points to the first predecessor
with the same eight-character display prefix. The live rendering can contain
names or prose and is checked separately on synthetic fixtures.

### Arithmetic

Every real operand is the 16 lowercase hexadecimal digits of its big-endian
IEEE 754 binary64 representation. Preserve signed zero. Probabilities and
confidence are in the inclusive interval from zero to one. Keep an absent
score distinct from zero. A legacy interval with inverted bounds retains its
original comparisons.

For a probability condition with an answer, `order` is a permutation of
the distinct condition labels. Missing terms contribute zero. A repeated
label contributes once. The recorded `mass` must equal the recomputed bits.
`left64/1` adds from left to right starting at positive zero.
`compensated64/1` accumulates each rounding residual in a second binary64
sum and adds that correction at the end when nonzero. See the
[arithmetic decision](../decisions/ADR-0040-replay-upgrades-and-recovery.md)
for the exact operations. Replay never sorts the original traversal or
renormalizes a distribution.

### Inclusive limits

| Resource | Maximum |
|---|---|
| One member | 1 MiB, depth 16, 100,000 values and 256 UTF-8 bytes per decoded string, including keys |
| Full stored record | 32 MiB, depth 65 and 1,000,000 values |
| Questions and labels | 256 questions, 2 to 255 labels each, 16,384 label positions in total |
| Rules and requirements | 512 rules, 8,192 label references, 256 slots and 4,096 allowed variant references |
| Decisions | 16 declared actions, 512 proposals, 8 output positions, 16 direct predecessors, 199 upstream decisions |
| Restrictions and observations | 2,048 translations, limitations and provider restrictions combined, and 4,096 reason entries |
