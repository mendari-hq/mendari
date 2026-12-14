# Retrying registry administration

Local implementation and evidence, 2026-12-12. The prepared checkout was
`16ce10f7`. The [retry contract](../../docs/decisions/ADR-0037-the-retry-contract.md)
and [registry log](../../docs/decisions/ADR-0039-the-log.md) apply. The parent
plan and engine changes were read at `7f3d6903`. The two histories remain
separate.

All 13 writes under `/api/registry/` accept an optional `Idempotency-Key`.
The seven signed operations under `/registry/v1/` retain their own protocols.
This change carries no release or deployment decision. The registry stays at
`mendari-registry/4` and the engine at `mendari-engine/5`.

## Caller contract

Use a new random UUID for each logical write. Reuse the same key with the same
method, path, query and JSON on a transport retry. Quoted and legacy bare keys
are accepted. The decoded value is 1–255 printable ASCII characters. A missing
reply can mean the first request committed. The server remembers a commit
for 24 hours, measured by its own database. An expired key or a rotation of
the engine's input hash key starts a new identity. Reconcile outstanding
requests before a rotation. Keep all instances on the same derivation.

The Python client takes an existing session cookie (`name=value`) and
its active organization. It never combines the session with a bearer
credential. With the administrator's URL, session and saved UUID, this
example revokes an issuance whose original reply was lost.

```python
from mendari.client import Client

with Client(url, session_cookie=session_cookie, organization=organization) as client:
    issued = client.mint_publisher_token(namespace, "publisher", days=14, key=request_uuid)
    if issued.unavailable.get("token") == "shown_once":
        client.revoke_publisher_token(issued.body["id"])
```

On the first successful mint, deliver the one-time value directly to its
intended recipient. If the value was lost, revoke that token by id and
mint another with a fresh key. Never infer current validity from a replay.
A replay of an issuance has no token or hash. Its use and revocation fields
are null as at issuance. Use the authenticated list for current state.

The dashboard gives each registry form submission one UUID. It reuses
the original organization pin on membership deployments and sends
`X-Mendari-Principal` with the opaque id of the signed-in person. With a
key, that optional header can only narrow access. A change of person
between attempts gives a terminal 409, even if the replacement is also
an administrator in the same organization. The dashboard keeps its busy
retry policy and makes at most one further recovery attempt for a dropped
connection or truncated JSON, starting within 15 seconds. If the original
mint was lost, the page identifies the token to revoke and never opens
a dialog for a missing secret.

A successful replay keeps its HTTP status and has `Idempotent-Replayed: true`.
A JSON answer adds `replay.complete` and `replay.unavailable`. For issuance
the latter is `{"token": "shown_once"}`. Revocation has an empty 204 body.
Use the same key on a retryable 409, 429 or 503 with `Retry-After` within
the overall deadline. A 400 for an unsupported or malformed key, a 422 for
a changed request, a terminal conflict and a 410 for missing evidence
require reconciliation. The client never falls back to an unkeyed request.
A request without a key retains ordinary operation semantics.

## What commits

The engine guard still checks origin, login, current membership, permission,
organization pin and notice. Both its pre-charge lookup and the middleware
select the mounted registry's `IdempotencyKeys` by the trusted route. The
scope is the acting organization plus the person's opaque id. A reviewer
acts in the configured review organization. The holder and reviewer
checks run again before returning a prior result. Another organization
can independently use the same key. The engine and registry also have
separate key domains on a shared physical database.

The opening joins the scoped key lookup and database clock to an existing
single-row read. It can see a winner even when an ordinary row is absent.
A hit precedes mutable preconditions, and an earlier state refusal checks
for a concurrent winner. The final `hub_idempotency` insert guards all
inserts, updates, deletes and the staged `hub_events` group in the same
`commit_with`. A short guard keeps nothing. A cut with no returned counts
is resolved from the authoritative key before answering. A successful
no-op commits the key alone. The same opening checks the registry mark
under its own lock, including when no chain insert will fire the writer
trigger. No engine receipt or replay body is stored.
The scheduled retention job checks the registry's mark and purges expired
keys on its unchained pool, separately from the engine's purge.

| Python client call | HTTP status | Evidence for the answer |
| --- | ---: | --- |
| `claim_namespace` | 201 | The original scoped claim, reset to the verified pending projection, and its original normalized display name. No later keys or note. |
| `add_publisher_key` | 201 | The immutable key id, matched to the public key and the held namespace. A repeat by the owner can bind another key without taking another slot. |
| `mint_publisher_token` | 201 | The issuance event and the initial projection of that owner's token row. Only the first successful response carries the secret. |
| `revoke_publisher_token` | 204 | The path's token id and its permanent revocation in the acting organization. This includes a successful no-op. |
| `register_site` | 201 | The creation event and original pending site with no keys. |
| `add_site_key` | 201 | The site and its original key set through the addition. The proof and PEM are absent. |
| `revoke_site_key` | 200 | The site, key ids, dates and compromise state through this revocation. The path must name the correct site and key together. |
| `decide_site` | 200 | The decision event and its restricted site projection before any closure. The reviewer cannot be the creator or act for the site's organization. |
| `decide_namespace` | 200 | The claim decision, with its note and time. Its public statements and applicable countersignatures commit with it. |
| `set_publisher_type` | 200 | The namespace and the closed type from the matching request. The writer checked or set that very value under the lock. |
| `review_version` | 201 | The exact review on this version and digest. Later reviews cannot replace its ordinal, checked assessment or publisher claims. |
| `recall_version` | 201 | The stored signed recall and original version view. A replay never signs again. |
| `delete_version` | 200 | The original tombstone and safe version metadata. A prior recall counts as the single withdrawal. No archive or card is returned. |

An event reference consists of its unique predecessor and its hash. The
reader checks the link, event kind, actor and subject, then verifies the
row hashes against the historical projection. A version's exact spelling,
digest and archive hash bind its submission. Its review, acceptance and
withdrawal events are read through that transition, including private
sources from before the log bridge. A public statement is never used as
evidence of the private row. No replay changes the public withdrawal set.
Adding a publisher key, confirming a publisher type and revoking a token
bind the existing object id and the matching request fingerprint. Each
can succeed without a new business event. The other ten operations keep
only the two event hashes in the existing result references. For repeated
creations and reviews, the reader also checks the requested fields. A reference to a
different site name, issuance lifetime or review by the same person fails
closed. The key table remains trusted storage. The registry chain does
not independently authenticate a key-to-event mapping.

Approval verifies the pending archives one at a time on a reader. The
writer checks the version rows, content-addressed archive references,
key set and original chained evidence again. A concurrent new candidate
or key invalidates that check. Retry with the same key. A concurrent
deletion drops its candidate and the existing public-statement rules
apply. As in publication, this uses the invariant that archive bytes are
immutable at their verified SHA-256. The registry's only insertion of an
existing hash leaves its bytes unchanged. A shared archive reference
is checked before taking the lock. A concurrent deletion can leave
unneeded bytes for a later purge, while a valid new publish cannot bind
the same signed archive to another version.

## Local evidence

The first SQLite selection failed 18 tests. Each of the 13 route cases
rejected a valid key with 400. The first client and schema checks failed
because the prepared client had no session option or registry operations.
Further failing cases exposed an expired registry key left by scheduled
retention, verification of archive bytes under the lock, a repeat signature
after a stale lookup, and deletion of bytes with a simulated second reference.
Further tests found a key-only no-op that could outlive a migration and
swapped same-person references that could answer with different fields.
The implementation addresses each without changing schema, event payloads
or prior row fixtures. A Chromium test first found two publisher tokens
after a committed reply was replaced by a retryable 503. It now finds
one token, with no secret displayed. A check for redundant live views
first failed on all five publisher key, token and version operations it exercised. The
holder check now shares the keyed opening. A keyed reviewer reads the
immutable target before the write and its history at the event afterwards.

The synthetic tests use the real FastAPI app, in-process clients, disposable
SQLite files, per-test Postgres schemas and a disposable database for
transaction-pooled tests. They cover loss before dispatch, after commit and
during body delivery, selected before/after commit cuts, simultaneous
owners and a forced loss of both preliminary key reads. The last case
compares the business tables, including archives and public statements,
after the final guard loses. Other cases exercise replacement state,
role changes, signer rotation, restart, distinct key domains, exact cap
boundaries, key-only success, a paused purge process and signed-log proofs.
A separate canary checks registry key rows, diagnostic logs, error bodies,
captured spans and metrics for disclosure of the raw header, cookie, token,
token hash, proof, public key and issuance label. It also checks that key
hashes and fingerprints do not appear in diagnostics.

The test selections below overlap. The measurements and test counts
describe this checkout, separately from the parent's engine work.

| Selection | Result |
| --- | --- |
| Registry retry modules | 227 passed across SQLite, direct Postgres and PgBouncer, plus both subsequent telemetry cases in the compatibility run. |
| Shared client, idempotency, telemetry, lock inventory, OpenAPI and retry policy | 351 passed, 16 skipped. All eight applicable pooled Postgres cases passed separately. The other eight combinations pair SQLite with a Postgres-only pooler. |
| Registry browser screens, including lost responses and accessibility | 28 passed in local Chromium with the synthetic membership fixture. |
| Follow-up header, API, dashboard, telemetry and vocabulary checks | 38 passed, including both databases for the principal change. |
| Broader registry and lock selection | 1,374 passed, four skipped and four failures also reproduced on the prepared base, detailed below. |
| Changed Python coverage | 259 local tests passed under coverage. Against `16ce10f7`, `scripts.check_coverage.against` counted 819 of 850 statements and 285 of 316 branches, 94.68% combined. This selection cannot establish repository-wide floors. |
| Static checks | Ruff lint and formatting passed. Mypy checked 760 source and test files. All nine import contracts passed. |

Reproduce the local matrix after setting the test database and transaction
pool URLs as in `CLAUDE.md`, using only disposable test resources.

```sh
uv run --offline --frozen pytest -n 2 tests/test_registry_retr*.py
uv run --offline --frozen pytest -n0 -s tests/test_registry_retry_edges.py -k write_costs
uv run --offline --frozen pytest -n0 tests/test_lock_tables.py tests/test_no_wait_under_lock.py
uv run --offline --frozen pytest -n0 -m browser tests/browser/test_registry*.py
```

## Measured cost

`test_registry_write_costs` runs the 13 operations and three successful no-ops
with and without keys, then replays all 16 keys after later changes. It
observes the registry backend's lock in isolation, using the existing
database timer and the project's Postgres wire counter. The cases use
one pending version at approval, a recall before deletion and one site
key. Profile the larger fixtures as part of the combined ratchet.

On both direct and transaction-pooled Postgres every new keyed success
used one statement in the round trip carrying its commit under the lock.
The 15 additional parameters are exactly `KEY_COLUMNS`. The no-ops had
no unkeyed business statement. They write just those 15 fields when
keyed. The key lookup, database clock and writer mark are in the existing
opening. The live and daily token limits now read two counts in one row.
No replay took the registry lock or added a business row or event.

The table records the same statement sizes, row counts and round trips
on direct Postgres 16.16 and the local transaction pool. Bytes and
parameters cover the statement carrying the commit under the registry
lock. Rows include the opening and the write's result. A key-only
no-op adds its count row. Request trips include engine sign-in and
authorization, reads and the answer. Each replay had zero statements
and zero rows under the registry lock.

| Operation | Unkeyed bytes / params | Keyed bytes / params | Rows unkeyed / keyed | Request trips unkeyed / keyed / replay |
| --- | ---: | ---: | ---: | ---: |
| Claim namespace | 864 / 26 | 1,268 / 41 | 8 / 8 | 11 / 15 / 17 |
| Add publisher key | 563 / 11 | 881 / 26 | 7 / 7 | 23 / 19 / 20 |
| Existing publisher key | 0 / 0 | 318 / 15 | 7 / 8 | 23 / 19 / 20 |
| Mint token | 658 / 17 | 1,063 / 32 | 7 / 7 | 23 / 19 / 21 |
| Change publisher type | 406 / 9 | 733 / 24 | 7 / 7 | 15 / 19 / 20 |
| Confirm same type | 0 / 0 | 327 / 15 | 6 / 7 | 15 / 19 / 20 |
| Review version | 749 / 17 | 1,195 / 32 | 7 / 7 | 24 / 30 / 23 |
| Approve claim | 2,067 / 31 | 2,502 / 46 | 19 / 19 | 22 / 26 / 21 |
| Recall version | 1,504 / 19 | 1,957 / 34 | 8 / 8 | 24 / 32 / 25 |
| Delete recalled version | 671 / 14 | 1,124 / 29 | 8 / 8 | 28 / 37 / 26 |
| Revoke token | 474 / 10 | 781 / 25 | 7 / 7 | 11 / 15 / 16 |
| Already revoked token | 0 / 0 | 307 / 15 | 6 / 7 | 11 / 15 / 16 |
| Register site | 498 / 18 | 895 / 33 | 7 / 7 | 11 / 15 / 17 |
| Add site key | 634 / 15 | 1,045 / 30 | 8 / 8 | 18 / 22 / 19 |
| Verify site | 509 / 12 | 932 / 27 | 7 / 7 | 15 / 19 / 21 |
| Revoke site key | 559 / 11 | 984 / 26 | 7 / 7 | 18 / 22 / 19 |

Narrowing the pre-write reads reduced first keyed publisher-key and
token-mint calls from 27 to 19 trips on the same fixtures. Keyed review,
recall and deletion fell from 35, 37 and 42 to 30, 32 and 37. Their
historical answer still costs a separate snapshot. Reading the related
events together brought the three replays from 30, 31 and 32 trips to
23, 25 and 26. The immutable review is selected by its exact subject
and the last event at or before the boundary.

These are medians across the 16 cases, one observation per case in each
phase, in the order **unkeyed / keyed / replay**. A measurement of zero
lock time for replay means no exclusive registry session was opened.
The machine was shared, with other suites running. One-minute load
was 50.76 at the beginning of the test selection and 26.62 at its end.
These times describe this run only. The operation mix and changing load
preclude a throughput or latency regression estimate.

| Backend | Registry lock held, ms | End-to-end request, ms |
| --- | ---: | ---: |
| SQLite | 0.68 / 1.40 / 0.00 | 6.50 / 15.66 / 7.01 |
| Postgres direct | 3.16 / 11.33 / 0.00 | 32.86 / 103.56 / 80.97 |
| Postgres via PgBouncer | 7.04 / 17.43 / 0.00 | 68.15 / 139.30 / 45.59 |

The broader Postgres selection and the final retry matrix were captured
in separate temporary directories using `MENDARI_LOCK_RATCHET=check`
and `MENDARI_LOCK_RATCHET_DIR`. Combining them with
`tests.lock_ratchet.merge` and comparing with the checked-in files using
`tests.lock_ratchet.judge` found **no additional statement or row
overruns**. The unchanged ratchet would reject **18 new write shapes,
13 parameter overruns and 10 byte overruns**. No baseline was written.

The byte overruns were publisher key addition, token issuance and
revocation, publisher type, version review, recall and deletion, site
decision, and both site key changes. Approval with a pending withdrawal
reached 53 parameters. Deletion without a prior recall had to withdraw
the version and reached 1,450 bytes and 36 parameters. That additional
case increased the byte overrun count from nine to ten. A wider set of
fixtures can move the maxima again.

## What remains for integration

- The prepared branch has 46 pending writes outside these 13. That count
  excludes the engine changes at `7f3d6903`. Recompute it after integration.
  The client and route inventories match on this branch. The seven signed
  protocols need separate equality, validity and nonce tests.
- The overlapping files with the parent change since their common base
  `d3b28f4a` are `client/_client.py`, `server/idempotency.py`,
  `server/api_docs.py` (under `src/mendari`) and
  `tests/test_client_contract.py`. Keep one session-cookie constructor,
  one `_reply`, the registry store selection in admission and settlement,
  and the parent's engine ownership, busy hold and result-kind handling.
  Keep the optional person check with the dashboard registry writes. The
  registry description runs once after engine documentation and
  recognizes an existing key header. Use the union of the mounted
  documents and match actual requests by method and route template.
- Four cases of
  `test_a_restored_machine_pin_cannot_clear_a_later_verified_withdrawal`
  in `tests/test_registry_cache_withdrawals.py` also failed against the
  unchanged `src/mendari` imported from `16ce10f7`. Run the file with
  `-k restored_machine_pin` to isolate them. Three cases retain
  trust after a local pin was lost or restored. One refused with a
  recalled-version error instead of the expected pinned-state error.
  This concerns offline trust after a pin rollback. It is separate from
  administration retries and still blocks a clean registry test run.
- Recheck lock shapes, bytes and parameters across the combined branch.
  This work does not change baselines, pins, versions, CI or marks.
  Keep the full repository coverage, retry simulations, prior-release
  upgrade and mixed-writer checks, independent review and authorized
  release steps as separate gates. Nothing here used a live registry,
  external credentials or a deployment.

## Integrated checks, 2026-12-12

The combined engine, FHIR and registry branch has 45 client methods for
keyed operations and 21 routes pending. The registry uses the same bounded
success reader as the two FHIR calls. Each retry keeps its first deadline.
The dashboard pins the selected organization and signed-in person.

The combined Postgres and SQLite selection passed 832 tests with one skip.
The previously failing machine-pin cases now use the independent machine
checkpoint. The lock trace confirmed all 18 new registry write shapes, 13
parameter increases and 10 byte increases. The 15 fields in one key row
account for the parameter increases. For claim approval the previous maximum
came from a different case, so its limit moved from 50 to 53. The largest
keyed token issuance measured 1,074 bytes. Confirming an existing key, an
already revoked token or an unchanged publisher type writes the key alone.
Deleting a version with shared archive bytes retains the archive. The measured
limits change no statement or row ceilings. The separate registry protocol
operations remain subject to their original nonce or digest checks.
