# E7 content and lifetime evidence

2026-12-12 · Original observations at `03f8027e`, extended from the integrated
local snapshot `fd1c3ea2`. Extended 2026-12-15 from `0c7ab91f`: the same reads on
Postgres, identity and session fields, database files and backups, and every value
a store sends. The original census used layout 0. The 2026-12-16 check
also covers the engine's proposed queue indexes on layout 1.
This is the current-catalog slice of [ADR-0041](../../docs/decisions/ADR-0041-organization-data-and-scale.md)
and [E7 sections 4 and 5](e7-organization-data-and-scale.md#4-inventory-by-content-and-lifetime).

**The physical inventory reconciles. End-to-end erasure remains open.**
After source erasure, both dataset readers refused access, yet the sealed
improvement dataset still held the input. A previously accepted proposal
and its event retained the case ID. A later review note or action argument
could also carry input text past a scheduled purge. The chains still verified.
Since 2026-12-19 each retention run erases the sealed copy and the later
notes, and an ended invitation's address 30 days after its end
([the rules](#the-retention-rules)).

Four additional findings matter for a cleanup design.

- **A grading purge previously left the assignment open.** After the draft
  disappeared, a grader who already had its id could still submit. The
  [grading tests](../../tests/test_data_lifetime_grading.py) now require
  the draft in the grade transaction. The round excludes erased items from
  open work. The assignment and grader links remain as history.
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

The layout 1 check uses the same read-only snapshot for the marker, the
complete catalog and the contents. Both original and shared catalogs must
match the installed definitions. The engine may add only the two reviewed
queue indexes. A missing index, an altered predicate or a future revision
fails the check. The grading race runs on ordinary layouts and both test
templates. The full set of content observations remains scoped to its
original catalog.

The Postgres catalog of a new store holds the same columns and is compared with the
same inventory by the same [catalog tests](../../tests/test_data_lifetime.py).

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
  documents to their field rules. All **1,477 paths** must match by field
  and kind. The two pins list 630 event paths and 838 base document paths.
  The [engine /5 compatibility entries](../../tests/pins/mendari-engine-5.json)
  add five interval keys to `written_rounds.report`, bringing that document
  to 170 paths, and the four of a version's findings to
  `store_versions.validation`. No test had stored a version that was not
  valid, so the pin held an empty list for it, though 0.5.0 and 0.5.2 already
  write and read those keys. Each key is optional in its document and required in the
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
opens its own read-only connection, SQLite or Postgres, and checks the complete
current catalog. On Postgres it reads every table, and every view it finds, in one
`REPEATABLE READ, READ ONLY` transaction outside the stores' sessions: a write
committed meanwhile is not in the answer, and a table or column the inventory does
not name is refused. It reads every table, opens retained synthetic seals, inspects JSON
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

**73 named observations reach 348 distinct fields in 75 of 79 tables.** The
remaining 244 fields have inventory rules and no direct lifetime observation
here. [Why none of the 244 can hold text](#which-fields-can-hold-text) is below. The [count check](../../tests/test_data_lifetime.py) counts a named
operation once across parameters. Each link joins one operation to one
field. Repeated reads, multiple markers, negative controls and different
storage modes do not multiply the operation count.

| Disposition | 0.5.2 observations | Current observations | 0.5.2 links | Current links | 0.5.2 distinct fields | Current distinct fields |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Covered | 13 | 29 | 35 | 90 | 27 | 64 |
| Retained | 24 | 43 | 118 | 315 | 96 | 292 |
| Unsupported | 1 | 1 | 1 | 1 | 1 | 1 |
| Total, fields counted once | 38 | 73 | 154 | 406 | 112 | 348 |

`covered` means the specified removal, omission or other scoped operation
was observed. `retained` identifies a surviving value or link, including
intentional history. `unsupported` identifies the refused direct erase.
In the current union 56 fields have covered observations alone, 284 have
retained observations alone, seven have both and `decisions.record` has all
three. The seven are `notes.sealed`, `store_files.data`, `decision_inputs.ciphertext`,
`memberships.pending_email`, `idempotency_keys.principal`, `store_datasets.data` and
`invitations.email`. No status applies to every use
of a field. The count excludes incidental reads and values first created
by cleanup, such as the registry deletion reason.

| Field check | Catalog | 0.5.2 reach | Current reach | No direct witness |
| --- | ---: | ---: | ---: | ---: |
| Inspect content | 91 | 39 | 91 | 0 |
| Restrict identity | 126 | 22 | 112 | 14 |
| Check scalars | 292 | 43 | 136 | 156 |
| Check numbers | 83 | 8 | 9 | 74 |

Version 0.5.2 reached 99 engine-only fields, ten registry-only and three
shared. The current checks reach 249 engine-only fields, 96 registry-only
and the same three shared.

### Which fields can hold text

Each of the 592 fields has one answer, checked by
[the classification tests](../../tests/test_data_lifetime_classes.py). When in doubt the
answer is "could".

| Answer | Fields | Observed | Not observed |
| --- | ---: | ---: | ---: |
| Holds a person's words, a name, an address or case content in ordinary use | 49 | 49 | 0 |
| Could hold it: nothing proves otherwise | 246 | 246 | 0 |
| Cannot: a number, a time, a digest, a random id or a word the code lists | 297 | 53 | 244 |

"Cannot" needs one of three grounds.

- **Its type (83).** The column stores numbers.
- **The source (93).** [The source reader](../../tests/support/data_lifetime_origin.py) follows
  the expression each insert and update gives the column, through names, rows and functions,
  to what the engine makes for itself. A parameter, a value read from a row, a call it does not
  follow, or a dict or list that other code may have changed ends the proof. A statement it
  cannot read ends the proof of every column of its table. One whose table the code works out
  ends it for the tables its module may name, which the reader lists (`COMPUTED`), and in any
  other module for every table. It does not look for code that hides a write, such as `setattr`.
- **A review (121).** A person read the writers of the column. The
  [manifest](../../tests/contracts/data_lifetime.json) gives the reason, the shape and a hash of
  the code read: the column's writers, which the source reader finds, the functions the review
  names besides, and the module's constants they use.

A new column is "could" until somebody looks, and so is a reviewed one as soon as any code under
its hash changes. `uv run python -m tests.support.data_lifetime_text` lists those to read again,
and `--read FIELD` records one that has been. The hash does not watch a caller the review does
not name.

The inspector also refuses a stored value that is not of the shape its field is held to: text
in a digest, a sentence in a column that takes one word of the code's, printable text where
random bytes belong. So each witness checks the classification against what the product stored.
The 244 fields that cannot and have no observation do not get that check, and a lone word passes
for any other: which word it is rests on the source or the review. A digest or an id can still
name a person to somebody who holds the other half: "cannot hold text" is not "anonymous".

Every field that holds or could hold text now has an observation. Two of the last 21 to get one
take a value of one fixed form: `hub_tickets.commitment` and `hub_tickets.nonce`, 64 and 32 hex
digits. They stay "could", as the same one-time value in `hub_site_nonces` does: the caller
chooses the digits. `hub_namespaces.publisher_type` and `hub_token_use.token_id` stay "could" too,
since the method that writes each takes what its caller gives.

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
| improvement | covered | Erasing one of two sources blocked reuse, a proposal, creation of another copy and a queued job. The original seal still opened to both complete cases until the next retention run, whose sweep emptied it whole. The second organization's dataset remained usable. |
| proposal | retained | After reopening, the proposal still named the accepted case and its dataset. The creation and acceptance events each retained the dataset ID in both the subject and payload. Both `dataset_bytes` and `dataset_records` raised `StoreError` with status 409. Opening the seal recovered the original JSON Lines byte for byte. The input text appeared only in that dataset body. |
| younger_note | covered | A review note made two days later repeated the source marker. A one-day scheduled-age purge removed the input but the note still disclosed it to a reviewer. The later note sweep of the same retention run cleared it, before the note's own deadline. |
| action_note | covered | A caller repeated the input in an action two days later. A reviewer and the inspector found both the escaped Unicode marker and the ASCII control in separate trials after the scheduled purge. Only the encrypted input was removed. The later note sweep then cleared the note under encrypt. Under off the source is in the record, so the note waited for its own deadline and the record stayed intact. |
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
| open_assignment | retained | Both ids and grader links survived a zero-day scheduled purge. Both queues and the round showed zero open assignments. Reopening refused both submissions and close counted no grades. |

#### [Uploads, completed evaluation and deletion](../../tests/test_data_lifetime_uploads.py)

| Observation | Status | Specific evidence |
| --- | --- | --- |
| expired_upload | covered | Scheduled and command retention removed the expired parent, its organization, creator, timestamp, size and digest, and the indexed part bytes without a new upload. A sibling stayed readable and an active lease deferred removal until release. |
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

### Observations added from `0c7ab91f`

#### [People, keys and sessions](../../tests/test_data_lifetime_identity.py)

| Observation | Status | Specific evidence |
| --- | --- | --- |
| invitation_address | retained | An accepted and a revoked invitation both kept the invited address, the token's digest and who ended it, as they ended. |
| ended_address | covered | 30 days after an invitation was accepted, revoked or left to expire, the sweep emptied its address. The row stayed, and the person who accepted kept the address on their own. |
| bound_address | covered | Binding at sign-in cleared the pending address from the membership. The person's own row then held it. |
| removed_membership | retained | Removal ended access. The bound row kept the person's id. The pending one kept the address it was made for, with nobody ever having signed in. |
| api_keys | retained | A revoked and an expired key kept their label, digest and scope, and each label is in an event for good. The secret was on no row. |
| access_tokens | covered | Revoking a client deleted its tokens. The next issuance deleted the expired ones, equality included. |
| expired_token | covered | With no later issuance the sweep retention runs removed the expired token at equality and after 30 days. A later token remained usable after reopening. |
| sessions | covered | Logout, a one-time take and ending every session deleted the five kinds that hold data. The two kinds of used claim kept a digest alone, outlived every logout and went at the first sweep at or after expiry. |
| idle_sessions | covered | All seven kinds survived a sweep one second before expiry and disappeared at equality or after 400 days without another sign-in or claim. A current user and claim survived reopening. |
| alerts | retained | A delivered and a failed alert kept the whole body sent, 400 days on. Success cleared the last failure's code. The recipient's answer and the address were never stored. |
| rotation_settings | retained | Two rotations left a setting for each retired key, named by its id, and the current target. The text's first seal was on no row. |

#### [Files and backups](../../tests/test_data_lifetime_media.py)

| Observation | Status | Specific evidence |
| --- | --- | --- |
| sqlite_pages | retained | SQLite alone. See below. |
| restore | covered | A backup made before the erasure, restored, opened both texts, and passed the full verification, notes included. Nothing in the copy said the item was erased. The database the restore replaced did, and erasing again from it (ADR-0042, `mendari recovery erasures`) removed both. Where that database is gone, a recovery journal replays it, if the store was enrolled in one before ([its tests](../../tests/test_recovery_lane.py)); off by default. Made with SQLite's backup and a raw copy of the files, and with `pg_dump` and `pg_restore`. |

After an erasure no row holds the text. The SQLite files still can. The original
trial measured the following two connection defaults before writers set their
own deletion mode.

| Where, after the erasure | secure_delete off | secure_delete on |
| --- | --- | --- |
| Main file, before a checkpoint | The whole note or its seal, and the sealed input | The same |
| Main file, after the checkpoint and the last close | The first characters of the note or of its seal. Under `encrypt` the deleted input's seal whole, which the key still opens | Neither |
| Log, when the note had not been folded in | The whole note or its seal until a checkpoint. The last close makes one and deletes the file | The same |

File writers now request and check `PRAGMA secure_delete=ON` on each connection.
The same four trials (plain and encrypted, each starting with both defaults)
now reproduce the right column. An ignored setting stops the writer. A read-only
store can still verify the file. See also
[`test_sqlite_connections.py`](../../tests/test_sqlite_connections.py).

The witness remains **retained**. Since 2026-12-17 every erasure (an input, a note, a
grading round's close) tries `PRAGMA wal_checkpoint(TRUNCATE)` with a busy timeout of 0,
so it never waits for another connection, and counts the attempt
(`mendari.store.wal_truncations`: `truncated` or `incomplete`). With no reader in the
way, the erased text is in neither file when the erasure answers. A reader holding a
snapshot keeps the frames: the erasure still answers at once and counts `incomplete`,
and `mendari phi purge` (and the scheduled purge, where a SQLite server is asked for it)
waits for readers up to the lock's bound, exits 1 (`wal: incomplete`, a partial run)
when they still hold it, and truncates once they are gone
(`test_an_erasure_truncates_the_log`, `test_a_reader_s_snapshot_never_stalls_an_erasure`,
`test_the_scheduled_purge_truncates_a_sqlite_log`). Nothing schedules a purge on SQLite,
so a SQLite server retries what an erasure of its own left incomplete every minute, without
waiting, until it completes (`server/wal_retry.py`, counted `retry`;
`test_a_retry_finishes_what_an_erasure_left_and_never_waits`,
`test_the_server_retries_on_a_schedule_of_its_own`). An erasure on the command line beside a
running server is not retried: its bound is the next `mendari phi purge` or the store's last
close. A file
written before writers required `secure_delete` is compacted once with
`mendari phi purge --compact` (`VACUUM`, then the truncation;
`test_compact_clears_free_pages_written_before_secure_delete`). Postgres keeps its own
log: nothing changes there. Another writer holding the lock gives the same `incomplete`
at once (`test_another_writer_never_stalls_the_request_path_s_truncation`), and an error
from the attempt, after the erasure committed, is counted `incomplete` and logged by its
type, never failing the answer (`test_a_truncation_that_fails_never_fails_an_erasure`).
The erase commands make that one attempt themselves, without waiting, and say when it
did not complete; only the purge waits, and its waiting checkpoint holds the write lock,
so other writers wait with it (`docs/deploying-with-phi.md`). The tests do not cover
media, snapshots or older backups.

### Observations added on 2026-12-16

Each runs on SQLite and Postgres and checks a reopened store. Each covered one
fails on both when the cleanup it names is taken out. That was tried by hand with 17 changes to
the product, one at a time: each of the seven fields a cleared connection empties, the key purge
in each store, the purge of the key rows alone, the day sweep, the run detail, the job's lines
and its claim, each when the report is written and when the job fails, and the one-time values.

#### [Records of the engine](../../tests/test_data_lifetime_records.py)

| Observation | Status | Specific evidence |
| --- | --- | --- |
| connection | covered | Clearing a connection emptied its address, its sealed token, who set it, and the origin an operator allowed with who allowed it. The events kept the origin and who set it. |
| cleared_connection | retained | The row of a cleared connection kept its organization, its agent and who cleared it after a zero-day purge and reopening. |
| retry_keys | covered | The retention job's purge removed a retry key past its day with both its parts, and left another organization's live key with its own. |
| monitor_days | covered | Listing a day removed the finished day eight days before it, with its organization and the run that claimed it. A day exactly a week old stayed. |
| run_detail | covered | A maintenance job's next run replaced the detail code its last run left. |
| job_lines | covered | Between two slices the job's row held the finished case's ledger line, its subgroup in clear. Writing the report emptied it, and so did failing once the version was withdrawn, and so did retention's idle job sweep once the job was more than 30 days old. |
| job_error | retained | A job whose version was withdrawn first ended as failed and kept the reason, which named the version's digest alone. |
| client | retained | A revoked client's token was refused. Its name, organization, scope, public keys, and who made and revoked it stayed after a zero-day purge and reopening. |
| person | retained | After the only membership a person had was removed, their row kept the name, issuer and subject, and the organization, membership and handled request kept the links and who acted. |
| replaced_key | retained | A rotated key past its overlap was refused. Its row kept the organization, who made it, its preset and the id of the key that replaced it. |
| promotion | retained | Retiring a promotion ended its service. The reference, the note, the authors, approver and retirer stayed, as did the version, dataset, job and report behind it and a revoked signing key. |
| governance_names | retained | A lifted hold and two revoked approvals kept the organization, the agent, its digest and each person who acted, on their rows and in their events. |
| deployment | retained | A deployment replaced by a later one kept its environment, release, agent and provider names after a scheduled purge, and a replaced capability statement its version. |
| decision_names | retained | Erasing two linked decisions kept their organization, agent, recommendation, reported outcome, workflow run and links, and who erased the notes. The input was on no row. |
| round_names | retained | A closed round erased its texts and kept its organization, agent, rubric and maker. |
| version_checks | retained | 30 days after withdrawal the private files were gone. The version's row kept its datasets' labels, the agent it was copied from and its author. |
| usage | retained | 400 days on, each retention sweep left a day's counts under the caller's, the organization's and the provider's names. |
| pins | retained | A changed pin replaced the key and who pinned it. The registry's address, the publisher's name, the new key and who pinned it stayed after a zero-day purge. |
| log_stream | retained | A leaf of the signed log kept the organization of a decision whose input was erased. |

#### [Records of the registry](../../tests/test_data_lifetime_registry.py)

| Observation | Status | Specific evidence |
| --- | --- | --- |
| registry_retry_keys | covered | The registry's purge removed a retry key past its day with both its parts, and left another organization's live key with its own. |
| site_nonces | covered | Keeping a site's next signed record removed another site's one-time value older than the accepted time, and left the new one. |
| publisher | retained | A refused claim, a revoked token and a revoked key kept the publisher's name, the token's label and owner, the public key, the reason and each person who acted. The token itself was on no row. |
| site | retained | A closed site kept its organization, name, review note and each person who acted. Its revoked key kept the public key and who added and revoked it. |
| recall | retained | A recalled and deleted version lost its archive. The signed recall with its reason, the deletion's reason and actor, and the publisher's whole signed evaluation stayed under the version's name. |
| site_report | retained | Deleting the version and closing the site left the ticket, its commitment and one-time value, and the site's signed report whole. |

#### [The last fields that could hold text](../../tests/test_data_lifetime_fields.py)

| Observation | Status | Specific evidence |
| --- | --- | --- |
| job_claim | covered | A slice that dropped a paid case left its refusal's words on the job's row. Going on with a person's confirmation, to the report or to a failure, cleared them. A pause nobody confirms stays. |
| registry_log | retained | A version was deleted and the log's key replaced. Every signed head, the successor's introduction and the stored walk stayed under the log's own name. The leaves and the walk kept the publisher's namespace, and the control entries the log's name. |
| engine_log | retained | A decision's input was erased and the log's key replaced. Every signed head, the successor's introduction and the stored walk stayed under the log's own name, and the walk named the organization. |
| checkpoint_statement | retained | Two days' signed statements outlived the erased input, every scheduled purge and the replacement of the key that signed the first. |
| acceptance | retained | A counter-signed version was recalled and deleted and lost its archive. The registry's signed statement stayed as it was. |
| publisher_use | retained | A namespace's only token and key were revoked and it could publish nothing more. Its publisher type and the last use of that token stayed. |
| version_findings | retained | 30 days after withdrawal the private files were gone. The version's row kept what its validation found, with the name its author gave a test. |
| pull_record | retained | 30 days after withdrawal a pulled version's files were gone. Its row kept the registry's address, the publisher's namespace and its key. |

Three earlier observations also read two more fields each: who decided a proposal and for which
organization, an invitation's organization and roles, and an alert's event and organization.

Two findings came out of this. Neither is asserted as right by a test.

- **A job that failed kept its partial ledger lines. Fixed.** [`JobStore._fail`](../../src/mendari/evals/store_jobs.py)
  cleared the claim and left `store_jobs.lines`, a subgroup value in clear among them, after the
  version's files were purged. The write that ends the job now empties the lines. Only the report
  step read them afterwards: a repeated request compares the row with the one it saw. Where the
  lines are gone it now holds the job to having every case kept, beside the checks it already made
  of the failure itself. [Tests](../../tests/test_job_failure_lines.py) on both databases cover a
  lost answer, a taken-over lease and two processes failing one job at once. On Postgres, direct
  and pooled, they cut the connection while the `COMMIT` runs, where nothing is kept, and after
  it lands. The sweep of abandoned uploads, which retention runs, empties the lines that an
  earlier release left on failed jobs. It needs no migration. An advance under way then, or sent
  again after a crash, still answers the job's end: the lines of a failed job are left out of
  what a retry key is held to, and every other change is still refused.
- **A job nobody finishes ends 30 days after it was made** (decided 2026-12-17). A sweep of its
  own, which retention runs after the upload sweep, fails a job still running `IDLE_JOB_DAYS`
  (30) after its `created_at`, with the write `JobStore._fail` makes: state, error and end, its
  lines emptied and its claim given back, and no event, counted in the answer as `idle_jobs` (`core/agent_store.py`, `end_idle_jobs`; [tests](../../tests/test_job_expiry.py)).
  The age counts from creation, since nothing records when a job last moved: a job whose cases
  were all decided and whose report was never written is lost with the rest, which the owner
  accepted. A queued job holds no line and is left alone. A time that cannot be read ends
  nothing and stops nothing; a row another transaction holds waits for the next sweep. A retry
  key left reserved on such a job is refused as changed (`409`), as for any job failed meanwhile.
  The end comes at a retention run, not at an advance: until one reaches the job it can still be
  advanced, which `docs/deploying-with-phi.md` says. Refusing at an advance was weighed and left
  out: `JobStore.advance` would need a terminal write of its own on every keyed step's path
  (the settled key, the pause, the report's step), the most intricate code of the store, for a
  window that a scheduled retention bounds at a day.
- **Nothing aged out of 37 of the 49 fields that hold text.** They had retained observations
  alone. The owner has decided their retention: [the rules](#the-retention-rules) below. Two of
  the 37 now have a sweep, 26 are the record, and nine are kept as doubtful.

### The retention rules

Decided by the owner, built 2026-12-19 at `mendari-engine/6`, whose tables, event kinds and
payload keys do not change.

- **(a) Invitation.** The address of an ended invitation (accepted, withdrawn, refused or expired)
  is erased 30 days after it ended.
- **(b) Source.** Personal text that is not part of the record is erased when its source is,
  later notes and sealed copies included.
- **(c) Record.** Audit history and signed reports are kept at least six years. No automatic
  deletion of them is built, and a healthcare lawyer confirms the period before real patient data.
- **Doubtful.** Kept, deleted by nothing, until the owner decides.

A field is under (c) when a chained event or a signature covers the value, or the event repeats
it: changing the row would break a verification, or leave the same words in the chain.
[A test](../../tests/test_retention_sources.py) holds this table to the 37 fields.

| Field | Rule | Why |
| --- | --- | --- |
| `invitations.email` | (a) | The chain has a digest alone. Emptied by `erase_invitation_addresses`. |
| `store_datasets.data` | (b) | An improvement dataset is a sealed copy of reviewed inputs. Emptied by `erase_datasets`. An uploaded dataset has no source here and nothing erases it: that half is doubtful. |
| `audit_events.payload` | (c) | The chain. |
| `automation_holds.reason` | (c) | `automation.held` repeats it. |
| `governance_approvals.reference` | (c) | `governance.approved` repeats it. |
| `registry_approvals.reference` | (c) | `registry_agent.approved` repeats it. |
| `api_keys.name` | (c) | `key.created` repeats it. |
| `oauth_clients.name` | (c) | `client.registered` repeats it. |
| `feedback.expected_label` | (c) | `feedback.recorded` repeats it. |
| `eval_reports.report` | (c) | `eval.recorded` has its hash. |
| `eval_reports.ledger` | (c) | `eval.recorded` has its hash. |
| `eval_reports.dataset` | (c) | The report repeats it, and both are compared when it is read. |
| `written_rounds.header` | (c) | Verification holds it to what `written.round_created` chained. |
| `written_rounds.ledger` | (c) | `written.round_created` has its hash. |
| `hub_events.payload` | (c) | The registry's chain. |
| `hub_claims.note` | (c) | The registry's chain has the hash of the row. |
| `hub_deletions.reason` | (c) | The same. |
| `hub_evaluations.body` | (c) | The same, and the publisher signed it. |
| `hub_evaluations.dataset` | (c) | The same. |
| `hub_key_revocations.reason` | (c) | The same. |
| `hub_namespaces.display_name` | (c) | The same. |
| `hub_publisher_tokens.name` | (c) | The same. |
| `hub_reviews.note` | (c) | The same, and `agent.reviewed` repeats it. |
| `hub_site_reports.body` | (c) | The same, and the site signed it. |
| `hub_sites.name` | (c) | The same, and `site.registered` repeats it. |
| `hub_sites.note` | (c) | The same, and `site.verified` or `site.refused` repeats it. |
| `hub_versions.metadata` | (c) | The same. |
| `hub_yanks.record` | (c) | The same, and the recall is signed. |
| `users.email` | doubtful | A person's own address. What ends a person's record (their last membership, or time since a sign-in) is not decided. |
| `users.name` | doubtful | The same. Reviews and events name the person by id, which the name explains. |
| `organizations.name` | doubtful | The chain has its digest alone. Nothing ends an organization. |
| `alert_deliveries.body` | doubtful | Organization, agent and counts, and no patient's text in what was read. Useful only while it is being delivered, but the only copy of what was sent. |
| `store_datasets.name` | doubtful | The uploader's label. Reports repeat it. |
| `store_datasets.report` | doubtful | The check's counts and case ids. An uploader's case id can be anything. |
| `store_jobs.header` | doubtful | No event has it. A finished job's report repeats it. |
| `store_promotions.reference` | doubtful | Who signed a version off, and on what. `store_version.promoted` does not repeat it, so the row is the only record. |
| `store_promotions.note` | doubtful | The same. |

Outside the 37, `memberships.pending_email` of a membership removed before its person ever
signed in keeps the address. It is not an invitation, so rule (a) does not name it: doubtful,
and kept.

**What a retention run does now**, after the purge by age, in the command and in the
schedule. Each step fails apart, is named when it does, and can be run again.

| Step | Counted as | What it erases |
| --- | --- | --- |
| `AuditStore.erase_later_notes` | `later_notes` | Each note still kept about a decision with an `input.erased` or `input.purged` event, whatever the note's age: reviews, ratings, held texts and an action's arguments. An action's arguments wait while the decision still awaits its review, which may release the action by name (ADR-0027): the first run after the review erases them, or the purge at their own age. Chained `note.erased`, reason `retention`, with the `retention_days` of the run, which the stored format requires: no key says the note went with its source. |
| `AgentStore.erase_datasets` | `erased_datasets` | Each improvement dataset with such a decision among its cases, whole: `data` empty, `state` `erased`. It was refused whole already. No event. |
| `AuditStore.erase_invitation_addresses` | `invitation_addresses` | The address of an invitation that ended more than 30 days ago, by the earliest of its acceptance, revocation and expiry. No event. |

Limits that follow from building it on the current tables:

- "Refused" is no state of an invitation: one refused to somebody (another address, already a
  member) stays open, and ends when it is accepted, revoked or expires.
- Between a source's erasure and the next retention run its copies are still there. A note
  written after the input went lasts until the next run, then goes.
- Under PHI mode `off` the record holds the input, nothing erases it, and so nothing follows it.
- An improvement dataset's cases are named only inside its body. Each run opens every one still
  kept. One it cannot read (its key is gone, its body is damaged, its row is past the bound of a
  read) is left, and the step is reported failed at every run until somebody looks, since a copy
  may remain.
- The purge by age, and an erasure on request, still take the arguments of an action that waits
  for its review, as they did before these rules. A review can then release that action by name
  without reading what it does: nothing refuses it. Refusing it would change what a reviewer may
  do, so it is the owner's decision, and is not built.
- A grading round's item does not say which decision, if any, its text came from. It goes when its
  round closes, or at the retention age.
- Neither the dataset's nor the address's erasure is in the chain, and the purge's chained
  summary counts none of the three. The notes' own events are there.

**What needs the mark after `/6`, not built.** Each changes a table, an event kind or a payload
key.

| Change | Exactly | Why |
| --- | --- | --- |
| The dataset's erasure, chained | An event kind `store_dataset.erased` on `store_dataset:<id>` with `org`, `dataset`, `reason` and, where a schedule did it, `retention_days` | Who reads the chain learns that the copy went, and when |
| The address's erasure, chained | An event kind `invitation.address_erased` on `invitation:<id>` with `org`, `id` and `reason` | The same |
| What the cases came from | A table `store_dataset_sources (dataset_id, decision_id)`, its primary key both, an index on `decision_id`, filled by `add_dataset` and, for older rows, by the migration where the body opens | The sweep finds a dataset by its source, opens nothing, and needs no key |
| An erased value that is no value | `invitations.email` and `store_datasets.data` nullable, with `invitations.email_erased_at` and `store_datasets.erased_at` | An empty string and the `erased` state stand in for them now |
| The summary's counts | Keys `later_notes`, `datasets` and `invitation_addresses` in `retention.purged` | The chained summary then counts all a run erased |
| Why a later note went | A key `because` in `note.erased`, with the one value `source_erased` | The event reads as an erasure by age, though the note was younger |
| The item's source | A nullable `written_items.decision_id` | A graded text can then go with its decision's input |

A rule for any doubtful field above may need one too: erasing a person's name or address needs an
event kind of its own (`user.erased`), and the promotion's note needs a commitment in
`store_version.promoted` before its row can be emptied and the history still checked.

### Every value a store sends

The inspector sees what a database holds when it looks. The
[recorder](../../tests/support/data_lifetime_writes.py) wraps the two ways a session
writes, for one test, and keeps each value sent with its table, column, operation and
row key, the ones cleared, replaced, deleted or rolled back since included. It opens them with
the inspector's own decoders. Each of these fails the test:

- a statement it cannot follow, which includes any text the database would compute or copy
  from another cell. It reads a lone parameter, a lone literal, and on a conflict the value
  the insert gave the same column. The database may compute a number column, which is
  trusted to hold a number;
- a value those decoders refuse;
- an upload part sent other bytes than it first had, even if replaced since. Only the last
  bytes make the upload its digest names, so the earlier ones cannot be opened. The product
  allows such a part; no witness sends one;
- a stored value that no recorded write to its own row explains.

The last check has limits. It does not compare number columns, NULLs or deletions, and a
value put back past the sessions in a cell that once held it looks recorded. A write that
does not give a row's whole key explains its values in any row of its table.

A field may be declared opaque only with a reason, and is then searched as bytes.

[Ten witnesses](../../tests/test_data_lifetime_writes.py) follow 35 markers. Each marker
must have reached exactly the fields `writes` in the manifest declares, 26 fields in
all, and each of those must be its source or a destination the inventory lists for one it
had reached. Seven markers reached none: what `hash` omits, the invitation's token, a
grading case id and the two claims' values are never sent, not even to be cleared.

One field was missing from every earlier look. **While an evaluation runs, its job row
holds the ledger's lines, the subgroup value included** (`store_jobs.lines`). Finishing
the job moves them to the report. The inventory already listed the copy.

The negative controls each write content in one transaction and take it away again, so
that the inspector finds nothing: a member under a JSON path no reader knows, a file's
bytes, a job row written after its evaluation ended, and an upload part with no parent.
Each is caught. So are a part whose bytes were replaced (by an update, a new insert or the
store's own second send), a write made past the sessions, one that repeats a value another
row was given, a text copied or computed in a statement, an insert of selected rows and a
witness that declares a copy the inventory does not.

## Reproduce locally

Run from the checkout root with the cached development environment. Set
`PYTHON` to the interpreter in that environment if it is outside the checkout.
The offline runs used Python 3.12.12 and SQLite 3.50.4 with one worker.
All 86 baseline lifetime tests passed before the extension. The revised
135 lifetime tests and the four existing SQLite catalog comparisons passed.
On 2026-12-15, with four workers, the 325 lifetime tests (the SQLite half of each pair
included) passed against PostgreSQL 16 and SQLite in 190 seconds. Without a Postgres,
213 passed and the 112 on Postgres were skipped, in 9 seconds.
On 2026-12-16 the 523 lifetime tests ran against both with three workers: 517 passed and
6 that need one backend were skipped.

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
To recount the latest published manifest and this checkout with the same
interpreter and environment, run the following with the release tag present.

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$PWD/src:$PWD" "${PYTHON:-.venv/bin/python}" - <<'PY'
from collections import Counter
from subprocess import check_output
from tests.support import data_lifetime as lifetime

base = lifetime.parse(check_output(["git", "show", "v0.5.2:tests/contracts/data_lifetime.json"]))
current = lifetime.read()
added = set(current["observations"]) - set(base["observations"])
assert "expired_upload" in added and len(added) == 35
base["text"] = current["text"]  # v0.5.2 had no classification: the counts do not use it
assert {k for k, v in base["observations"].items() if current["observations"][k] != v} == {
    "open_assignment", "expired_token", "idle_sessions",
    "proposal", "invitation_address", "alerts", "sqlite_pages",
    "improvement", "younger_note", "action_note",
}
for snapshot, data in (("v0.5.2", base), ("current", current)):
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

To run the same witnesses on Postgres too, export `MENDARI_TEST_DATABASE_URL` for
Mendari's own test container as `CLAUDE.md` shows and run the first pytest command
without the `unset` line. The restore witness needs `pg_dump` and `pg_restore`.

## Claims left open

The tests observe logical rows at selected boundaries. Transient writes are
intercepted in the ten flows above and in no other. The tests do not validate every producer, role or dynamic key value,
or establish complete lineage. The proposal witness covers acceptance before
source erasure. The action witness exercises a caller's proposal. Neither
establishes behavior for every producer, event variant or historical body.
The upload trials call the library's real lease, admission, refusal and
cleanup methods. The expiry test backdates real uploads against the database clock.
It checks both scheduled and manual cleanup. A [retry test](../../tests/test_outstanding.py)
replays a completed dataset request after both parent and parts have gone.
[Separate transaction tests](../../tests/test_unchained_sites.py) check rollback before
commit and skipping a locked parent. Independent source-to-grade links and partial
evaluation slices still need coverage. A separate two-connection grading test checks the event
order during purge. A [route test](../../tests/test_written_routes.py)
checks a retry of an already committed grade and refuses a new grade. The local registry used a
synthetic publisher key, with its regression worker disabled.
The inspector is bounded to small fixtures. It does not handle arbitrary
encodings, fragments in unrelated fields, modified copies or hosted archive
bindings. It opens a session's body only with the cookie a test gives it. Access
by an admitted worker, concurrent reads, migration, crash recovery
and cross-process behavior are unverified. A restore is witnessed as
bringing an erased item back, and as losing it again once the erasure is replayed from the
database that was replaced, or from a recovery journal on another machine where one is kept
([ADR-0042](../../docs/decisions/ADR-0042-erasures-survive-a-restore.md)). Postgres was read
as rows alone. Its dead tuples, WAL and replicas, a provider's snapshots, and
recipient copies, caches, traces and external retention need independent
evidence. 244 fields have no direct observation. None of them can hold text, by its type, the
source or a review.
The nine doubtful fields above still need a retention decision. A logical upload
sweep establishes nothing about earlier backups or physical media. Beyond one
[pooled run](../../tests/test_data_lifetime_identity.py) of the upload and expired
access sweeps, no pooler claim follows, and no scale, release or deployment claim does.
Rows 10, 11 and 14 of the engineering standard remain open.
