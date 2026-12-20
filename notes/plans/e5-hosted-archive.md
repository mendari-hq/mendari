# E5 phase 6. Hosted audit archive on AWS S3

The owner selected S3 Object Lock for the archive on 2026-12-12. The application
database stays on Neon. This is a design for review. Provisioning a bucket,
changing a production role, or locking objects for six years is a distinct
operational step. No live bucket or retention result is claimed here.

## Trust and storage

The archive is a general-purpose S3 bucket in a separate AWS account. The
account's administrator sets versioning and default retention of at least six
years in COMPLIANCE mode before the writer can run. The writer checks the
expected account, region, versioning, mode and duration. A stored configuration
alone cannot prove enforcement. A live acceptance run checks version IDs and
retention on individual objects and attempts forbidden operations under a
disposable prefix. This run requires an account and approval for the cost and
irreversible period. It must not shorten retention, add a delete marker, or
operate on existing log objects.

Object Lock protects a **version**. It permits newer versions and delete markers.
The bucket policy denies delete, retention changes, lifecycle changes, policy
changes and versioning changes to the writer. It requires create-only conditional
writes for immutable objects. Only `checkpoint` and `log-keys.json` may advance,
using the matching ETag of the previous version or a create-only first write.
Keep each version. On a conflict re-read and verify the winner, then restart
from it. Never turn a conflict into an unconditional write.

The writer uses temporary role credentials. The production Vercel identity
trusts only this project's production subject, audience and issuer. Preview,
development and forks cannot assume the role. Never place a long-lived AWS key
in the project. Restrict the target to the configured bucket, account, region
and prefix. Never follow an arbitrary redirect with credentials.

## Published objects

Use the layout in [the log specification](../../docs/spec/log.md) §8.2. Only
hash tiles, immutable head notes, the trust entry, the key document and the
checkpoint are public. Only the public tile and head prefixes are listable.
No event payload, case, nonce outside its entry, credential, or organization
identifier appears in a public object or path. Do not export whole-tree entry
bundles to public storage. Private bundles hold the entries the organization
can prove against the public tiles. The deployment's own stream, bridge and
key leaves require an operator-only bundle for full verification.

Assign a random 128-bit bundle ID once per origin and organization. The authority
is the independent store. A database writer could otherwise remove or roll back
an authenticated local binding. Keep a private, create-only mapping indexed by
a domain-separated keyed digest of the origin and organization. Reserve its
reverse mapping first, also create-only. A writer that loses a race takes the
winner after verifying both directions. A collision gets another random ID.
Use a durable key independent of the rotating signing key, and refuse a missing
or mismatched mapping after the first export of the stream. Reads use a role
scoped to that exact prefix. An authenticated administrator can read only the
binding and signed-size bundle count of their current organization. Register
this check before the general log reader permission. Refuse open mode and
unbound requests, accept no organization or prefix from the browser, and
return no-store responses. An auditor collecting every bundle verifies the result with the
independent verifiers. A tenant holding just its own stream cannot attest the
other streams or a deployment-wide history.

## Commit protocol

1. Load the configured origin and trusted public root from outside the database.
   Bootstrap only from a local signing key bound to that origin or a separately
   configured root. A row cannot introduce its own trust anchor. The first
   public root is immutable. Refuse the wrong origin, root or truncated history.
2. Read the latest locked checkpoint, its keys and the unique preparation that
   follows it, if one exists. A crash between the first key introduction and
   the first checkpoint must not lose that introduction. Validate signatures,
   monotonic time and size, consistency and introduction history against the
   external root. Refuse an inaccessible store once it is configured. The
   signer checks the externally accepted prefix of keys and the prepared or
   committed head before signing, including a cold start, rotation from the
   command line and a job following a restore. Follow every prepared successor
   from a stale checkpoint, cross-check later public heads and fail closed on
   missing or unreachable objects. A reopened origin needs a fresh prefix.
3. Read committed heads and the corresponding tiles and stream entries from
   one database snapshot. Recompute leaf hashes and check inclusion, stream
   membership, origin and consistency before publishing. Compare every changed
   tile level against the computed tree. A paired change of entry and leaf hash
   can otherwise escape a root check that reads a stored parent. Check `org_n`
   against the stream walk, since that index is unsigned. Stage bounded pieces,
   release the database snapshot, and only then perform network writes. Never
   wait for a network operation under the chain lock.
4. Before publishing any part of the snapshot, create a private, immutable
   preparation at a key determined solely by the predecessor checkpoint's
   digest (a distinguished start for the first). It binds exactly the next
   signed head in size and time order, its key history, and its predecessor.
   Bind progress pages to this target, the object hashes and the version IDs.
   Only the first conditional
   create can win. On collision, verify and finish that exact preparation before
   attempting the next. Do not move past a prepared head the database no longer
   contains. This makes a crash or concurrent stale worker recoverable before
   a public tile or introduction can claim a name.
5. Write changed tiles and private bundles first, cut to the signed size. A
   repeated immutable name must hold identical bytes and retain its protection.
   Write the verified key document before the first head that needs it. Append
   the committed head notes in order, then advance the checkpoint last. A stale
   worker cannot move either mutable object backwards. Require SHA-256 on PUT.
   Verify the version, checksum, COMPLIANCE mode and retention from each version's
   metadata, including a retry. Check for six calendar years from creation and
   an unexpired deadline. Before year six, renew retention on objects needed to
   verify later heads. A crash at every boundary
   must leave the last complete checkpoint usable and a retry able to finish.
6. The scheduled integration and export share a time budget. Limit every read
   and write in size and elapsed time, including credentials and retries. A
   partial run reports its position and resumes. Expose counts and fixed error
   codes only. A storage fault must not change a decision. A configured archive
   the signer cannot check stops signing and raises an alert. Reserve budget
   for export and alerting before integration. Report signed and archived lag
   separately. Never begin another operation after its deadline.

## Acceptance

- Run both verifiers on a reconstructed export after ordinary writes, key
  rotation, same-size heartbeats, partial tiles and an interrupted export.
- Replay a lost write response and race two exporters. Prove an immutable name
  cannot change and neither the key set nor the checkpoint can roll back.
- Refuse a substituted root, missing object, wrong account or region, null
  version ID, short retention, governance mode, or an absent or bad checksum.
- Reject a different tenant's bundle and anonymous private reads and listing.
  Prove a path discloses no organization ID. Include bundle ID integrity and
  collision cases, a deleted mapping and a changed log origin.
- Check a deployment's first signed head from the external store and independently
  compare it with a client-held head. Measure the longest gap to external coverage.
  Until the live checks run, state the deployment limit explicitly.

References include [S3 Object Lock](https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-lock.html),
[conditional write policies](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes-enforce.html),
[retention metadata](https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-lock-managing.html)
and [Vercel federation with AWS](https://vercel.com/docs/oidc/aws).

## Implementation and evidence on 2026-12-12

When a page receipt and its immediate successor are absent, the writer
now lists at most one later receipt under that head's private progress
prefix. A later acknowledgement or an incompatible completion count
means the old boundaries cannot be determined. Refuse before restaging.
A 768-leaf and a 1,024-leaf interruption trial with a wider restart page
cover two and three consecutive missing receipts. Neither a one-page
budget nor unlimited work permits skipping the surviving receipt.
The writer uses its existing bucket listing permission. This check adds
no public listing. A stream crossing its time budget reports a deadline,
so the scheduler can distinguish it from an oversized archive object.

The implementation uses the separate owner-side inspector for versioning and
bucket configuration. The writer uses a separate role and checks current and
version-specific metadata. A user request never exchanges credentials. The
scheduled writer projects each verified binding into an encrypted row for a
single administrator's organization. Restoring this cache can only show the
original binding and an older covered size. It has no role in assigning an ID.
Signing and rotation require the outside identity and the committed or prepared
signing floor. The publisher checks the data behind the checkpoint.
The operator procedure is in [Log export](../../docs/operations/log-export.md#hosted-archive-on-s3).

### What publication checks

The first restart check covered only the pending head. Losing a tile or an
unchanged tenant's bundle below the checkpoint could leave the next head
unrecoverable, even on a same-size heartbeat. Before exposing a successor, the
publisher now walks the ordered notes and authenticated preparations from the
root. It reads the progress records in order and derives required object names
from their cursor intervals. It checks every full tile at every level, the
exact partials of the previous checkpoint, every private stream including
operator and deployment entries, and both directions of each tenant binding.
An older partial that neither export needs can be absent.

For the candidate it checks all acknowledged pages, including the last page
just written. Each object has to match the receipt's SHA-256 and version ID.
The previous export plus these additions cover the candidate. The completion,
key document and public note must be readable at their confirmed versions and
the note must be next in the listing before the conditional checkpoint write.
The checks rely on immutable versions remaining available between reads and
commit. Storage offers no atomic snapshot of all these names.

A missing progress record does not erase later acknowledgements. The next
receipt fixes the missing page's end. A completion also fixes the page count.
Where those records or a committed cursor establish prior publication, the
writer stages the signed page again, checks its existing bindings and exact
stored bytes and can recreate only the receipt. It checks surviving pages
before starting more work, even with a one-page budget. No storage call runs
inside the database snapshot. A trailing page with no evidence of prior
acknowledgement follows the usual create-only retry.

A repair needs the corresponding signed database rows, page boundaries within
the current limits and the objects needed to reproduce that page. This can
include an older partial. If the missing receipt held the only copy of a
version ID, the repair can attest only the currently protected version matching
the restaged bytes. Every surviving version claim still binds. Retain progress
records and bindings for as long as later checkpoints depend on them.

For consecutive missing receipts at the end of a completed head, the
writer first checks all the missing pages against the completion count
and cursor. It reads their existing objects before storing any repair.
This prevents a retry at a lower leaf or stream limit from fixing an
incompatible first page in place. The pass uses one database snapshot
per page. A restart repeats the pass for any suffix still missing.

The synthetic tests interrupt durable writes, race exporters, exercise receipt
gaps with one-page and unlimited budgets, and interrupt reads and replies at
the deadline. They cover recorded HTTP responses, rejection of an older or
unrelated identity and private recovery across signing-key rotation. In a
separate local sweep, loss, changed bytes and changed versions at each of nine
required paths blocked both growth and a heartbeat in all 54 cases. After a
receipt gap, both budgets recovered the same 768-leaf checkpoint and both
offline verifiers accepted each copy with the database closed.

A mock clock charged one unit per storage call for two growing heads and a
heartbeat. Testing every cutoff from zero through one past the 125 operations
gave 127 runs with no request after the cutoff or unconfirmed head in a result.
An independent enumeration of required widths for 80 synthetic histories
from 1 through 1,000,002 leaves found each live tile and bundle exactly once.

### Work and limits

Validation streams the history in listings of up to 100 heads. It holds the
current cursors, a bounded page of object references and bounded concurrent
reads. The data page still covers up to 4,096 leaves and 256 changed streams,
with earlier tails materialized in groups of 16. A cursor still includes all
streams. Private records have a 16 MiB ceiling, hash tiles 8 KiB, and bundles
at most 256 records at the existing per-entry limits. Publication never builds
a whole export in memory.

For one checkpoint the number of object reads grows linearly with the signed
history, progress pages and required objects. The bytes include repeated key
documents and stream maps. Publishing many heads in one run repeats this work
for each prefix, so total reads can grow quadratically with the number of
heads. A healthy idle call validates the current prefix without attempting a
write. A heartbeat needs the same prefix even though it adds no leaves.

The page budget limits newly staged and repaired pages. It does not limit the
reads needed to validate a checkpoint. One invocation must have time for the
entire validation pass, publication records and final write within the shared
monotonic deadline. A cutoff returns `more` with only confirmed progress.
An operation in flight can finish late. A late reply can hide an accepted
checkpoint, which the next run reads back. Recovery also refuses a late
verifier result. Cold retries repeat validation, so a recurring timeout can
prevent publication indefinitely. The 240-second job reserves five seconds
to record status. Bootstrap, existing publication, integration and export
share the remaining 235 seconds. Once prior publication finishes, half the
remaining time can start integration turns. The last turn can run longer.
On expiry a confirmed position retains its signed timestamp. The local
organization binding cache can lag a committed checkpoint when no time
remains to project it. Measure both delays before activation.

### Local measurements

The [earlier trials](e5-trials/hosted-synthetic.json) measured writes and
retained bytes before the full validation pass. Their read counts and timings
describe that earlier implementation. These local computations cannot establish
AWS latency, cost, permissions or the live interval to independent coverage.

| Synthetic events | Organizations | Heads | Writes | Bytes including old versions |
|---:|---:|---:|---:|---:|
| 10,000 | 4 | 4 | 121 | 2,469,073 |
| 100,000 | 64 | 26 | 2,307 | 55,539,379 |
| 1,000,000 | 8 | 246 | 9,577 | 241,925,196 |

The initial cap of 24 changed streams per page caused 104,854 writes and
2,691,744,996 retained bytes with 64 interleaved organizations. More than
256 interleaved streams can still require multiple retained partials per head.

The [new trials](e5-trials/hosted-recovery.json) count calls to the mock
bucket, including misses, and bytes returned by GET, including repeats. The
publication totals include bootstrap and every growing head through a cold
heartbeat. The heartbeat column is part of that total. Each separate idle
retry made zero writes. After the database closed, both offline verifiers
accepted all three recovered exports.

| Events | Publication GETs | Bytes read | Publish (s) | Heartbeat GETs | Heartbeat (s) | Idle GETs |
|---:|---:|---:|---:|---:|---:|---:|
| 10,000 | 455 | 7,897,209 | 2.19 | 123 | 0.033 | 112 |
| 100,000 | 25,324 | 413,565,246 | 16.09 | 1,070 | 0.505 | 1,059 |
| 1,000,000 | 1,081,474 | 29,860,317,642 | 257.76 | 8,612 | 1.396 | 8,601 |

At one million events the heartbeat alone read 239,971,934 bytes.
Each heartbeat made four writes. Counts matched the preliminary pass, which
took 484.03 seconds to publish all 246 heads.
These runs had no scheduled cutoff. The full catch-up took longer than the
entire 240-second job budget in both runs. This does not measure the
time needed to publish one new head against live storage. The raw data
includes machine load, listing calls and both verifier times. A mock GET
omits transport, role exchange and provider overhead.

### Publication with a deadline

The publisher now reuses one bounded pool of four workers for a call.
The scheduled job gives outstanding signed heads priority before signing
more. Once caught up, it gives integration half of the remaining time,
reserving the rest for publication. A later invocation starts with the
last confirmed checkpoint and checks the saved progress again.

The [bounded trials](e5-trials/hosted-bounded.json) used the same synthetic
histories. Each time limit below covers bootstrap and growing heads on one
fresh publisher. The total includes a separate untimed cold heartbeat.
The idle retry made no writes. Python and TypeScript verified all four
recovered directories after the application database closed.

| Events | Limit per call (s) | Growth calls | Total (s) | GETs including heartbeat |
|---:|---:|---:|---:|---:|
| 10,000 | 7 | 1 | 0.24 | 455 |
| 100,000 | 15 | 1 | 4.71 | 25,324 |
| 1,000,000 | 120 | 1 | 76.58 | 1,081,474 |
| 1,000,000 | 20 | 4 | 80.28 | 1,088,859 |

With 20 seconds per call, confirmed sizes were 430,082, 659,458, 839,682
and 1,000,002 leaves. The first three calls requested continuation.
The longest elapsed call was 20.001 seconds including cleanup. Both
million-event runs retained 9,577 object versions totaling 241,925,196
bytes. Restarting required 7,385 more GETs and 203,890,427 extra bytes read.
The cold heartbeat still read 239,971,934 bytes. A limit too short to
check the predecessor and acknowledge progress can still stall publication.
These shared-host measurements use memory-backed storage. Actual time
with S3, the sustainable publication rate and external lag remain open.

The first three trials made 16, 82 and 932 listing calls, two more each
than the earlier recovery trials. The extra checks look for surviving
receipts after an apparent gap. The growth rows count timely checkpoint
acknowledgments. A lost reply can leave that count short. The harness now
compares reconstructed heads with the signed source history, including
commits confirmed only after a restart.

For an offline repeat with the dependencies cached, run from the repository root.

```sh
uv sync --offline --frozen --no-python-downloads
(cd verifiers/log && npm ci --offline --ignore-scripts --no-audit --no-fund && npm run build)
.venv/bin/python -m tests.support.archive_trial --events 10000 --organizations 4 --invocation-seconds 7
.venv/bin/python -m tests.support.archive_trial --events 100000 --organizations 64 --invocation-seconds 15
.venv/bin/python -m tests.support.archive_trial --events 1000000 --organizations 8 --invocation-seconds 120
.venv/bin/python -m tests.support.archive_trial --events 1000000 --organizations 8 --invocation-seconds 20
```

The figures above are from before 2026-12-19. [The next section](#runs-that-read-what-is-new-2026-12-19)
replaces "What publication checks" for the history below a checkpoint, and these counts.

Open acceptance work includes an authorized disposable-prefix drill, independent
inspection of locked versions and custodian policies, CloudFront delivery,
organization-scoped access, the first deployed checkpoint and the longest
measured gap to external coverage. No live resources were created in these trials.

The tool for the last of these exists since 2026-12-16: `scripts/check_engine_log.py coverage --export
<whole copy> --listing <aws s3api list-object-versions>` checks a copy of the archive with both verifiers
and measures the longest time between two heads by the bucket's own clock
(`docs/operations/log-export.md`). It was tested on synthetic exports and listings with known gaps
(`tests/test_log_coverage.py`). It has read no bucket.

## Runs that read what is new (2026-12-19)

**The defect.** Before each new head a run walked the archive from its first head, and it signs at
least one head every 30 minutes. Cost and time therefore grew with the square of the age. At 15 ms a
read (assumed, never measured against S3) the 235 seconds would have run out after about 3.2 months
at 90 events a run and 2.5 at 684. After that no head could be published.

**Measured.** Requests to the bucket in memory for one new head, on synthetic data with three
organizations and a deployment stream. "Before" is the code of 0.6.0 publishing one head on a cold
process. "After" is more than that: the job's whole sequence, with the identity, what is outstanding,
the signer's anchor and the publication. The full check is counted apart.

| Past heads | Before, 90 events a head | After | Before, 684 events a head | After |
|---:|---:|---:|---:|---:|
| 25 | 150 GET, 4 LIST | | 270 GET, 4 LIST | |
| 50 | 240, 4 | | 480, 4 | |
| 100 | 426, 4 | 62 GET, 5 LIST | 897, 4 | 68, 5 |
| 200 | 797, 5 | 62, 5 | 1,734, 5 | 69, 5 |
| 400 | 1,537, 7 | 62, 5 | 3,402, 7 | 65, 5 |
| 1,000 | 3,760, 13 | 63, 5 | 8,415, 13 | 69, 5 |
| 2,000 | 7,463, 23 | 61, 5 | not run | 69, 5 |

The old code asked for 3.7 and 8.3 GET more for each past head and 1 LIST more for each hundred. The
new code with no memory makes the same walk: at 400 heads, 1,553 and 3,419 GET for the job's whole
sequence. A new head made 10 to 18 PUT in every case. The number moves by the tiles
and bundles a head happens to fill and by one partial tile a level of the tree.

A full check of 2,000 heads at 90 events read 7,467 objects in 4 slices. One of 1,000 heads at 684
read 8,424 in 5. No slice read more than 2,063. Repeat any of it:

```sh
uv run python -m tests.support.archive_growth --events 90 --heads 100,200,400,1000,2000
uv run python -m tests.support.archive_growth --events 90 --heads 100,200,400 --forgetful
```

`tests/test_archive_checks.py` holds both: the growth without a memory, and no more than 8 requests
between the run at 50 past heads and the one at 2,000.

**What the walk protected, and what finds it now.**

| Fault or attack | Before | Now |
|---|---|---|
| Wrong mapping key, root or identity | Every run | Every run |
| Checkpoint or key document older, missing or changed. Its completion, note or next preparation missing | Every run | Every run |
| A head after the checkpoint that no preparation explains | Every run | Every run |
| A new head that forks from the checkpoint | Every run, by the consistency proof from the signed root | The same. The partial tiles of the archive's own right edge must also give that root |
| A tile at the right edge missing or changed | Every run | Every run, by the root |
| The tail of a stream that grows missing or changed | Every run | Every run in which it grows |
| A torn upload, or a page of the new head lost after its receipt | Before the head is public | The same |
| An object below the edge missing, changed, or replaced under another version | Every run | The full check |
| The same bytes under another version at the edge | Every run | The full check |
| Another organization's bundle, its binding or its reservation. The operator's bundles | Every run | The full check, or the run in which that stream grows |
| An earlier head or preparation missing, changed or added | Every run | The full check |
| A page receipt missing | Every run, and rebuilt | The full check, and rebuilt |
| The whole archive put back to an earlier, consistent state | Not found. The run published over it again | Every run, while the database has its row |

So the change gives up time, not coverage. A fault only the full check finds can have new heads above it
for as long as the gap between two checks: at most the interval or the duration of a check,
whichever is longer, and then one duration. With a check of 4 to 9 days that is 11 to 18 days. Object
Lock is what keeps such a fault from happening. The check tells whether it did.

**What is kept, and where.** One row of `settings`, `log.archive.<location>.checks`, of under 2 KB. It
holds the newest head verified, how far the full check came, and when the last complete one began and
ended. It is sealed with AES-GCM under the key of the organization bindings, derived from the mapping key
and bound to the bucket, account, region, prefix, origin and root. It names digests and receipts, and no
organization. No schema, event or mark changes.

- Whoever writes the database, holding no key, can delete the row or alter it (the next run checks from
  the first head and signs nothing until it ends) or put an older one back (the run checks what came
  since, and the last complete check looks older). They can delay publication, as they could already by
  deleting a head. They cannot make a check pass over an object nobody read.
- **An older row also undoes a recorded fault**, and so does a database restored from before it. The next
  run then publishes above the fault. The check is due again, finds it again and alerts again, but the
  stop does not hold for whoever puts the row back before every run. If the check
  in that row is more than a slice short of the fault, the alert does not return either: the check stays
  where it was, and after 30 days its age asks for attention. Only a record under a signed head would hold (the next mark, below).
- A row replaces only the row the run read, so two runs never merge what they claim. A fault is written
  over whatever is there.
- The cursor is read again from the receipt the row names and compared by its digest. A place the archive
  does not bear out is no place to start from.
- The age counts from the beginning of a check, since no object was read before it. A date ahead of the
  clock counts as no check.
- The interval is seven days and the slice 2,048 objects. A check of up to 1.47 million objects ends in
  time for the 30 days the operator's check allows. That is about 398,000 heads at 3.7 reads and 175,000
  at 8.4, where six years at one head a run are 105,000.

**What storage says of a fault.** In a locked bucket a version cannot be erased, so a lost object is a
delete marker and a replaced one is a later version, often with no lock. The S3 adapter refuses both by
an error, as it reports an outage. The two are told apart since the review of this change: `Damaged`
where S3 answered for the object and the answer is no locked object of the archive, which is a fault
(`log.untrusted`, and nothing is verified any more), and any other error, which proves nothing. After
such an error in the full check, the row says `stopped`, and the next run reads that page or head again
before it signs or publishes. An outage therefore costs one page read twice. An object never answered
for stops publication for as long as it is not. Only the run that met it has published above it. Before this, a run signed and published one more head above such a fault each time.

**Runs that overlap.** A run whose row is not at the checkpoint, since another published or wrote the row
meanwhile, has found no fault. The signer gets `Unchecked` in place of an anchor, the job publishes what
is left, and answers `more` with no alert.

**Where it stops.** A first run on an archive that already exists, a lost row and a fault check from the
first head with the whole time of the run, and nothing is signed until the checkpoint is reached. Most of
those reads wait for one another, about 3 a head. At 15 ms that is one or two runs after three months of
one head a run, and 23 to 29 runs, or 12 to 15 hours, after six years. Reading several heads' records at once would shorten
it. It is not built, since no such archive exists.

**The rotation command.** `mendari log rotate-key` opens the archive without the row and signs after the
checkpoint as it did in 0.6.0, whether or not this deployment has checked up to it. `session` takes the
store and `anchor` then raises `Unchecked`, so closing this is one argument in `cli.py`. That file is in
`SOURCES` of `tests/support/signed_crossing.py`, so it changes only with a new rehearsal of the crossing.
Until then the runbook says to wait for a run that answers
`"more": false`.

**For the next mark.** Nothing here needs one. Two things would be better with one, and neither is
proposed on its own: an event in the chain for each full check completed (its size, beginning and end), so
that the record of checks is itself under a signed head and cannot be replaced, and a table with a row a
check in place of one row, to show how their duration grows.

**Not shown.** No run against a bucket was made. The time of one read, the reads' order under S3, and the
whole sequence under the deployed function's limit remain for the drill on a disposable prefix.
