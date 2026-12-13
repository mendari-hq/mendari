# E7 content and lifetime evidence

2026-12-12 · Test-only work on integration snapshot `03f8027e`, SQLite layout 0.
This is the current-catalog slice of [ADR-0041](../../docs/decisions/ADR-0041-organization-data-and-scale.md)
and [E7 sections 4 and 5](e7-organization-data-and-scale.md#4-inventory-by-content-and-lifetime).

**The physical inventory reconciles. End-to-end erasure remains open.**
After source erasure, both dataset readers refused access, yet the sealed
improvement dataset still held the input. A previously accepted proposal
and its event retained the case ID. A later review note or action argument
can also carry input text past a scheduled purge. The chains still verified.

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

[The tests](../../tests/test_data_lifetime_proofs.py) use distinct synthetic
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
An incomplete upload, unavailable key, unsupported
envelope or malformed tested format cannot produce a clean result.

The manifest links **13 observations to 21 distinct fields**. The other
571 fields have no direct lifecycle witness here. The tests check each
field list against its named observation. Six operations are `covered`
within their stated scope. Six observations are `retained`, meaning the
specified text or identifier was still present. One operation was refused
and is marked `unsupported`. A field may have different outcomes
in different modes. No status confers whole-field or whole-store coverage.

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

## Reproduce locally

Run from the checkout root with the cached development environment. Set
`PYTHON` to the interpreter in that environment if it is outside the checkout.
The offline runs used Python 3.12.12 and SQLite 3.50.4 with one worker.
All 86 lifetime tests and the four existing SQLite catalog comparisons
passed. Ruff checks, formatting and mypy passed on the four Python files.

```sh
(
  set -eu
  unset MENDARI_TEST_DATABASE_URL MENDARI_TEST_POOLER_URL MENDARI_WRITE_PIN MENDARI_PIN_SEEN
  unset MENDARI_LOCK_RATCHET MENDARI_ROUND_TRIPS PYTEST_ADDOPTS
  export UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$PWD/src:$PWD"
  PYTHON=${PYTHON:-.venv/bin/python}
  "$PYTHON" -m pytest -n 1 -p no:cacheprovider tests/test_data_lifetime*.py
  "$PYTHON" -m pytest -n 1 -p no:cacheprovider tests/test_data_inventory.py -k 'every_physical_column and sqlite'
  "$PYTHON" -m ruff check --no-cache tests/support/data_lifetime*.py tests/test_data_lifetime*.py
  "$PYTHON" -m ruff format --check --no-cache tests/support/data_lifetime*.py tests/test_data_lifetime*.py
  "$PYTHON" -m mypy --cache-dir=/dev/null tests/support/data_lifetime*.py tests/test_data_lifetime*.py
)
```

Select `-k 'retained or unsupported'` on the first pytest command to reproduce
only the known survivors and unsupported operation. Reopens use the same process.

## Claims left open

The tests observe logical rows at selected boundaries. They do not intercept
every transient write, validate every producer, role or dynamic key value,
or establish complete lineage. The proposal witness covers acceptance before
source erasure. The action witness exercises a caller's proposal. Neither
establishes behavior for every producer, event variant or historical body.
The inspector is bounded to small fixtures. It does not handle arbitrary
encodings, fragments in unrelated fields, modified copies, live session
secrets or hosted archive bindings. Access
by an admitted worker, concurrent reads, migration, crash recovery, restore
and cross-process behavior are unverified. Recipient copies, caches, old
pages, WAL, replicas, backups, traces and external retention need independent
evidence. No Postgres, pooler, scale, release or deployment claim follows.
Rows 10, 11 and 14 of the engineering standard remain open.
