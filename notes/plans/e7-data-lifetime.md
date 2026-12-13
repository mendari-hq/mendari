# E7 content and lifetime evidence

2026-12-12 · Original observations at `03f8027e`, extended from the integrated
local snapshot `fd1c3ea2`. Test-only work on SQLite layout 0.
This is the current-catalog slice of [ADR-0041](../../docs/decisions/ADR-0041-organization-data-and-scale.md)
and [E7 sections 4 and 5](e7-organization-data-and-scale.md#4-inventory-by-content-and-lifetime).

**The physical inventory reconciles. End-to-end erasure remains open.**
After source erasure, both dataset readers refused access, yet the sealed
improvement dataset still held the input. A previously accepted proposal
and its event retained the case ID. A later review note or action argument
can also carry input text past a scheduled purge. The chains still verified.

Four additional findings matter for a cleanup design.

- **A grading purge left the assignment open.** The draft disappeared from
  the queue. After reopening, a grader who had already seen it could still
  submit a grade by assignment id. Closing the round refused the other
  pending submission.
- **Sealing an upload left derivatives in clear text.** Duplicate inputs put
  both case ids in the check report. In a separate evaluation the first 64
  characters of a subgroup value became both a report key and a ledger value.
  Both remained after the evaluated version's files were purged.
- **A verdict left the draft readable.** A reviewer could still open the
  released draft, the withheld draft and the denied agent proposal's arguments.
  Note and decision erasure cleared the corresponding bodies and salts.
- **The earlier file purge treated equal ages differently.** At exactly
  30 days after withdrawal, a version stamped at `.000` kept its private
  files. One stamped at `.123` lost them. The integrated fix compares
  instants. This grace period is separate from the decision purge.

## Census

Both isolated files and both orders of opening a shared file matched the
inventory and the current writer pins. Counts come from fresh disposable
SQLite catalogs after the writers close.

| Catalog | Tables | Columns | Inspect content | Restrict identity | Check scalars | Check numbers |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Engine /5 | 52 | 411 | 65 | 97 | 190 | 59 |
| Registry /4 | 28 | 184 | 26 | 30 | 102 | 26 |
| Shared, either order | 79 | 592 | 91 | 126 | 292 | 83 |

The intersection is exactly `rate_limits` with `bucket`, `tat` and
`expires_at`. Both callers exercise that one definition. The union has
496 TEXT, 13 BLOB, 53 INTEGER, 26 BIGINT and 4 REAL columns. No extra,
missing, repeated or mistyped field was found. Adding an unclassified
`decision_inputs.attachment` to the **observed catalog in memory** fails
the comparison even with unchanged pins. Removing a real classification
also fails. These controls leave the physical schemas alone.

## How to read the inventory

- [The manifest](../../tests/contracts/data_lifetime.json) declares each
  physical column once under its table. The table supplies its stores,
  purpose, source, writer modules, owner or parent relationship, intended
  readers, lifetime, possible destinations and unresolved questions.
  The [direct record writer](../../src/mendari/core/audit/_write.py#L279)
  appears on all six tables it can insert into, including the optional
  settings, notes, encrypted inputs and usage rows.
  Ownership describes the relationship to check. It does not prove that a
  database or application enforces access.
- [The resolver](../../tests/support/data_lifetime.py) checks the existing
  [first checks](../../tests/fixtures/data-inventory.json) independently of
  the new lifetime rules. An explicit SQL type and check are mandatory for
  each column. All 91 content columns also declare encoding, key purpose
  or absence, byte limit or unknown, and formats to inspect. Other fields
  use the declared storage type and check unless qualified individually.
  A limit for a whole request or group is labelled as such. A numeric
  affinity alone cannot validate a value.
- A column can override its table's lifetime or destination list. Each
  lifetime names the clock, cleanup operation and expected remainder.
  The bodies of notes and grading items have different
  lifetimes from the identifiers left behind. The `copies` list gives
  destinations to check. Where declared, `references` identifies the
  subset receiving only an identifier or commitment from that field.
  A note can repeat an input, while its event records a note
  ID and a salted commitment. An improvement case ID comes from the dataset
  body and the parent dataset ID comes from `store_datasets.id`.
  A listed destination alone does not prove a transfer. The 17 named
  media beginning with `@` give the custodian, disposition and evidence
  gap. Common media apply to every field, including backups and journals.
- [The nested paths](../../tests/contracts/data_lifetime_paths.json) bind
  65 engine and 29 registry event kinds and 18 engine and 3 registry
  documents to their field rules. All **1,473 paths** must match by field
  and kind. The two pins list 630 event paths and 838 base document paths.
  The [engine /5 compatibility entries](../../tests/pins/mendari-engine-5.json)
  add five interval keys to `written_rounds.report`, bringing that document
  to 170 paths. Each key is optional in a report and required in the
  inventory. Removing any one fails the comparison. An empty list still
  represents a known document. The pin's `*` and `[]` describe data-keyed
  objects and arrays. The check covers the observed vocabulary. It cannot
  establish every value, required member or historical variant. Opaque inputs and unpinned
  formats need their own readers. Settings, registry metadata and
  session kinds have separate closed key lists and bounded prefix forms.
- For both event payloads, each variant names the field through which to
  resolve the owner. Follow that field's table rule for the next step.
  Engine lookups match its subject declarations, including the person and
  deployment exceptions. A null hold owner means the deployment. Registry
  lookups cover all 16 committed row families. Public statements use their
  version's namespace. Site reports and tickets follow the site. A log
  stream or a listing is not proof of ownership.

## What the witnesses show

[The original tests and scope checks](../../tests/test_data_lifetime_proofs.py) use distinct synthetic
markers and count locations. [The inspector](../../tests/support/data_lifetime_scan.py)
opens a separate read-only SQLite connection and checks the complete current
catalog. It reads every table, opens retained synthetic seals, inspects JSON
and JSON Lines, checks declared base64 text attachments and normalizes
Unicode. For `action.proposed` the inspector decodes the JSON inside the
note's `text` after opening the plain or encrypted envelope. Invalid JSON,
duplicate members and malformed proposal shapes fail inspection. Review,
feedback and held output text remain free-form. Complete uploads count
once per assembled body after part order, length and digest checks.
Archive member names and bytes are read without extracting files.
The inspector checks file size and digest, and compares opened dataset
bytes with their stored SHA-256. It splits JSON Lines only at LF, so a
Unicode line separator inside a comment remains part of the string. The
two ledger readers validate the header and case population. Nullable note
and grading bodies must agree with the erasure stamps. A submitted grade
needs a 32-byte salt and a nonempty map of string levels.

The [negative controls](../../tests/test_data_lifetime_inspection.py) and
the grading and upload trials first locate a real marker. They then challenge
the reader with an untyped inline attachment, malformed encoding, changed
file, inconsistent erasure state, malformed grading body or grade, truncated
ledger or a same-length replacement dataset with the original digest. The
last case includes a valid replacement seal. Separate keyless inspections
fail on a remaining input, a younger note after input purge, an unclosed
grading item and the dataset after part cleanup. Fixture damage tests the
inspector only. No such edit counts as a cleanup operation.

### Counting the evidence

**26 named observations reach 79 distinct fields in 27 tables.** The
remaining 513 fields have inventory rules and no direct lifetime observation
here. The [count check](../../tests/test_data_lifetime.py) counts a named
operation once across parameters. Each link joins one operation to one
field. Repeated reads, multiple markers, negative controls and different
storage modes do not multiply the operation count.

| Disposition | Original observations | Current observations | Original links | Current links | Original distinct fields | Current distinct fields |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Covered | 6 | 10 | 16 | 26 | 12 | 18 |
| Retained | 6 | 15 | 12 | 81 | 11 | 64 |
| Unsupported | 1 | 1 | 1 | 1 | 1 | 1 |
| Total, fields counted once | 13 | 26 | 29 | 108 | 21 | 79 |

`covered` means the specified removal, omission or other scoped operation
was observed. `retained` identifies a surviving value or link, including
intentional history. `unsupported` identifies the refused direct erase.
In the current union 15 fields have covered observations alone, 61 have
retained observations alone, `notes.sealed` and `store_files.data` have
both and `decisions.record` has all three. No status applies to every use
of a field. The count excludes incidental reads and values first created
by cleanup, such as the registry deletion reason.

| Field check | Catalog | Original reach | Current reach | No direct witness |
| --- | ---: | ---: | ---: | ---: |
| Inspect content | 91 | 14 | 32 | 59 |
| Restrict identity | 126 | 2 | 7 | 119 |
| Check scalars | 292 | 3 | 36 | 256 |
| Check numbers | 83 | 2 | 4 | 79 |

Original reach was 14 engine-only fields, four registry-only and three
shared across 15 tables. Current reach is 66 engine-only, ten registry-only
and the same three shared fields. The original 13 observation definitions
and the path and writer pins are unchanged.

### Original observations

| Observation | Status | Specific evidence |
| --- | --- | --- |
| source | covered | One encrypted feedback note lost its body and salt. Decision erasure removed the separate input and evidence row and cleared the review note. Repeated erasure was refused. A second owner's input remained readable after reopening. |
| cutoff | covered | Command and schedule calls retained equality at a fixed UTC millisecond cutoff and removed the older input. A later cutoff removed the remaining two inputs and note. |
| omission | covered | Deployment hash mode or agent hash storage omitted the synthetic input and evidence. Deployment hash mode refused a free-text review note. |
| grading | covered | Close and zero-day purge each cleared both encrypted answers and contexts. Two graders submitted four grades. The stored report included the reason the clinician kappa interval was undefined and both bounds for the judge's weighted and pass/fail kappa intervals. Verification and inspection passed. |
| limiter | covered | Both callers removed the shared buckets at their own expiry millisecond. The later bucket survived the earlier purge. |
| staging | covered | A compressed synthetic member appeared in a two-part upload, a staged registry archive and a staged engine file. Finishing the upload and the two orphan sweeps each removed only their own copy. |
| immutable_input | unsupported | With off/full storage and no separate body, a direct erase was refused. The original input and evidence remained in the record. |
| legacy | retained | With a separate plain note, erase cleared the note and reported `still_in_chain`. The immutable input and evidence survived purge and reopening under encrypt, byte for byte. |
| improvement | retained | Erasing one of two sources blocked reuse, a proposal, creation of another copy and a queued job. The original seal still opened to both complete cases. The second organization's dataset remained usable. |
| proposal | retained | After reopening, the proposal still named the accepted case and its dataset. The creation and acceptance events each retained the dataset ID in both the subject and payload. Both `dataset_bytes` and `dataset_records` raised `StoreError` with status 409. Opening the seal recovered the original JSON Lines byte for byte. The input text appeared only in that dataset body. |
| younger_note | retained | A review note made two days later repeated the source marker. A one-day scheduled-age purge removed the input but the note still disclosed it to a reviewer. The next tested purge beyond the note's own deadline cleared it. |
| action_note | retained | A caller repeated the input in an action two days later. A reviewer and the inspector found both the escaped Unicode marker and the ASCII control in separate trials after the scheduled purge. Only the encrypted input was removed. The next purge cleared the note in both modes, leaving the off/full record intact. |
| registry | retained | The refused claim's note remained in the claim and registry event. The display name remained in the namespace after an engine purge in the shared file. This is separate registry history. |

### Additional observations from the integrated snapshot

Each trial uses the existing writer and reader, checks the result of a
specific operation and repeats the relevant checks after closing and
reopening the store. Inspections run through a separate read-only connection.

#### [Decision text and human notes](../../tests/test_data_lifetime_text.py)

| Observation | Status | Specific evidence |
| --- | --- | --- |
| attachment | covered | An inline FHIR text attachment became mapped chart text. A direct JSON chart held base64 JSON with an escaped Unicode marker. The input reader opened each original. Decision erasure removed the corresponding row, including its id. The decision kept its input hash. |
| hash_outputs | covered | Deployment hash and agent hash both omitted two drafts and three proposals' arguments. Deployment hash refused a review and rating with notes. Agent hash under off or encrypt allowed both human notes. Decision erasure cleared them without a separate input. |
| verdict | retained | Split review left both texts and the denied proposal's arguments readable in off and encrypt. All five original note references and commitments remained. |
| held_erasure | covered | Erasing the withheld draft removed only its text and salt. Decision erasure cleared the released draft, all three argument bodies and review note with their salts. States, commitments and erasure attribution remained. Off/full also retained the original input. |
| feedback | retained | Replacing a rating changed the current export. The original note, replacement and review were all readable on reopen. Decision erasure cleared the three bodies and salts. The two ratings, corrected answer, replacement link, reviewer, final label, note ids and event kinds remained. A fresh export skipped the erased case. |
| governance | retained | Lifting the hold, revoking the two approvals and erasing the input left the reason, references and registry address in their rows and events. The serving decision kept the governance reference and used the hold id. The registry approval was a local library write. |

#### [Grading](../../tests/test_data_lifetime_grading.py)

| Observation | Status | Specific evidence |
| --- | --- | --- |
| grade_history | retained | Two labellers saw one input-supplied draft. One graded it. Close cleared the body and ended the other assignment. The round header, exact ledger, item and assignment links, grader ids, grade, salt and matching commitment survived in off and encrypt. |
| open_assignment | retained | A zero-day scheduled purge removed the encrypted draft from both queues. Both assignments remained open. A submission by the first id succeeded after reopening. Close counted one grade and zero newly erased bodies, then the second submission failed. |

#### [Uploads, completed evaluation and deletion](../../tests/test_data_lifetime_uploads.py)

| Observation | Status | Specific evidence |
| --- | --- | --- |
| rejected_upload | covered | A schema refusal was recorded before cleanup. Its two indexed parts, parent id, size and digest were still present then. Explicit finish or the next upload's opening sweep removed those rows. A sibling stayed readable. The committed refusal still named the upload. |
| uploaded_cases | retained | The parts arrived in reverse order and split a UTF-8 character. After finish, both dataset readers recovered the two cases, including a base64 attachment in the attributes and a Unicode line separator. The clear check report named both duplicate-input cases, the dataset and digest in both off and encrypt. The internal consumption principal retained the upload id. |
| subgroup | retained | The encrypted two-case upload declared a value for the fixture's channel subgroup. After the evaluated version was withdrawn and its files purged, the first 64 characters remained in the report and ledger together with the misclassified case hash. The suffix, original case id and message appeared only in the dataset. The job still linked the version digest, dataset, header and report. |
| withdrawal | retained | The store verified and admitted a signed archive. After the private member and unique manifest were purged, the other owner still read the shared member. The withdrawn version kept its timestamp and file list, including the removed member's path and digest. The event retained the withdrawal reason. |
| registry_deletion | retained | After deletion, the singly referenced signed archive was absent and its reader returned 404. The listed version retained the original metadata and digest. The summary, reviewer, review id, note and event subject survived. The operation wrote its reason to the tombstone and event. |

The withdrawal trial passed a fixed UTC time to
[`AgentStore.purge`](../../src/mendari/core/agent_store.py#L1040). At 29 days
and one millisecond before 30 days, both trials retained both private files.
At equality on `731ee77a`, the `.000` trial removed zero and the `.123` trial removed two.
Reopening confirmed both outcomes. One millisecond later neither trial
had private bytes left. A 31-day sweep removed nothing further.
The earlier implementation ordered timestamp strings. The writer keeps
three fractional digits. At equality the cutoff omitted the fraction for
a whole second and used six digits for `.123000`.

The [current purge](../../src/mendari/core/agent_store.py#L1040) compares
the actual instants. It keeps both private files at equality and removes
them on the next millisecond while retaining the other owner's shared
file and the historical metadata. In the [store tests](../../tests/test_agent_store.py),
SQLite and direct Postgres retain each file through the exact boundary
in UTC and two other offsets. A cutoff one microsecond later permits
removal. A withdrawal timestamp whose instant cannot be established
does not establish expiry. No stored timestamp or event was rewritten.

## Reproduce locally

Run from the checkout root with the cached development environment. Set
`PYTHON` to the interpreter in that environment if it is outside the checkout.
The offline runs used Python 3.12.12 and SQLite 3.50.4 with one worker.
All 86 baseline lifetime tests passed before the extension. The revised
135 lifetime tests and the four existing SQLite catalog comparisons passed.
Ruff checks, formatting and mypy passed on the eight Python files.

```sh
(
  set -eu
  unset MENDARI_TEST_DATABASE_URL MENDARI_TEST_POOLER_URL MENDARI_WRITE_PIN MENDARI_PIN_SEEN
  unset MENDARI_LOCK_RATCHET MENDARI_ROUND_TRIPS PYTEST_ADDOPTS
  export UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$PWD/src:$PWD" RAYON_NUM_THREADS=1
  PYTHON=${PYTHON:-.venv/bin/python}
  "$PYTHON" -m pytest -n 1 -p no:cacheprovider tests/test_data_lifetime*.py
  "$PYTHON" -m pytest -n 1 -p no:cacheprovider tests/test_data_inventory.py -k 'every_physical_column and sqlite'
  "$PYTHON" -m ruff check --no-cache tests/support/data_lifetime*.py tests/test_data_lifetime*.py
  "$PYTHON" -m ruff format --check --no-cache tests/support/data_lifetime*.py tests/test_data_lifetime*.py
  "$PYTHON" -m mypy --cache-dir=/dev/null tests/support/data_lifetime*.py tests/test_data_lifetime*.py
)
```

Select `-k 'retained or unsupported'` on the first pytest command to reproduce
only the named survivor and refusal trials. Reopens use the same process.
To recount both manifests with the same interpreter and environment, run
the following from a checkout with the local integration commit.

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$PWD/src:$PWD" "${PYTHON:-.venv/bin/python}" - <<'PY'
from collections import Counter
from subprocess import check_output
from tests.support import data_lifetime as lifetime

base = lifetime.parse(check_output(["git", "show", "fd1c3ea2:tests/contracts/data_lifetime.json"]))
current = lifetime.read()
assert all(current["observations"][k] == v for k, v in base["observations"].items())
for snapshot, data in (("fd1c3ea2", base), ("current", current)):
    rules = lifetime.checked(data)
    seen = {k: r for k, r in rules.items() if r.evidence}
    print(snapshot, len(rules), "fields,", len(seen), "observed,", len(rules) - len(seen), "open")
    print("observations", Counter(o["status"] for o in data["observations"].values()))
    print("links", Counter(o.status for r in seen.values() for o in r.evidence))
    print("distinct by status", Counter(s for r in seen.values() for s in {o.status for o in r.evidence}))
    print("checks", Counter(r.check for r in seen.values()))
    print("stores", Counter(tuple(r.stores) for r in seen.values()))
PY
```

## Claims left open

The tests observe logical rows at selected boundaries. They do not intercept
every transient write, validate every producer, role or dynamic key value,
or establish complete lineage. The proposal witness covers acceptance before
source erasure. The action witness exercises a caller's proposal. Neither
establishes behavior for every producer, event variant or historical body.
The upload trials call the library's real lease, admission, refusal and
cleanup methods. No HTTP client retry, 24-hour expiry, interrupted lease,
concurrent grading, independent source-to-grade link or partial evaluation
slice was tested here. The local registry used a
synthetic publisher key, with its regression worker disabled.
The inspector is bounded to small fixtures. It does not handle arbitrary
encodings, fragments in unrelated fields, modified copies, live session
secrets or hosted archive bindings. Access
by an admitted worker, concurrent reads, migration, crash recovery, restore
and cross-process behavior are unverified. Recipient copies, caches, old
pages, WAL, replicas, backups, traces and external retention need independent
evidence. No Postgres, pooler, scale, release or deployment claim follows.
Rows 10, 11 and 14 of the engineering standard remain open.
