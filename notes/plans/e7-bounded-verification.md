# E7 verification memory and scale experiments

Proposed on 2026-12-12 for review under [ADR-0041](../../docs/decisions/ADR-0041-organization-data-and-scale.md).
The immediate target is a lower peak during ordinary full verification of
engine /5. Keep the public result, old catalogs, checkpoint semantics, order
findings and earliest failure unchanged. Leave registry /4, serving, writers,
hashes, pins, deployment and release criteria unchanged.

## Where memory goes

At `3eee7b8e`, the event walk takes 2,000 events per page, yet full
verification selects all decision rows and holds their record strings
and parsed objects through the end of the walk. The tail path accumulates
them over pages. All sealed notes and the payloads of all events which
reference notes remain live as well. The development harness itself
fetches every row of a table to fingerprint it.

## Proposed verification changes

All reads stay in one long, read-only snapshot. Neither raw records nor
their projections should be written to a scratch database for verification.
Use the existing event and decision indexes on both backends. Preserve
failure order by returning from the same logical stages as today.

1. Use the current ordered event pages for full and tail verification.
   Read just the referenced decisions in bounded batches for each page.
   Read direct parents separately where needed. Let the prior page go
   before moving to the next one. Preserve the exact checks of raw text,
   digests, clinical measurements, approval state and ordering. Never
   treat a count of valid decisions as proof of the chain.
2. For a full verification the existence of each direct workflow parent
   still has to precede the child. Batch the lookup of the earliest
   creation sequence for the page's parents before the first sequence of
   that page. Add creations on the page only after validating their own
   events. The existing tail check does not attest creations before the
   checkpoint. Preserve that distinction.
3. Replace the all-history maps of settled decisions and outcome labels
   with a second, narrow scan of the decision rows. Iterate by primary
   key within the same snapshot. For each batch aggregate the first
   creation, presence of a review and latest outcome sequence for each
   decision using the indexed event subject. Read only the final outcome
   payload for that decision. Reuse the existing row predicates, retaining
   just the earliest broken creation and total unchained rows. A broken
   creation still takes precedence over unchained rows. Keep malformed
   outcome detection at the original event in the first pass.
4. Keep the note erasure identifiers from the checked interval. For note
   verification, reread the interval after structural verification, in
   sequence order. Fetch referenced notes in bounded batches, attribute
   to the same decision and event, and preserve key availability,
   commitment, erasure and prefix counts. Preserve the handling of missing
   and malformed references and never disclose a row in an error. Keep
   verification and decryption outside the write lock.
5. Measure peak memory and query count by stage. The first change does
   not bound every category. Retained stop state and findings, erased
   note identifiers, checkpoints, administrative subjects, written
   rounds, store versions and stream state still cost space. A single
   unusually large row, a fan-out of workflow parents and maximum record
   sizes require explicit measurement. Keep these limits visible.

Compare the actual release candidate before and after using the same
fixture. Include valid historical writer marks, the published-wheel
controls, full and tail walks at page sizes 1, 2, 3, 7 and the default,
reordered parent and same-page edges, outcomes in multiple batches,
notes with missing keys, multiple independent faults and a concurrent
append while reading. Freeze test failures before implementation. Run the
current mutation and branch requirements. A different answer, a missing
check or unbounded materialization of every decision rejects the change.

## Measuring the workload

Retain the two established development sizes and their manifests.
For larger experiments add a separate explicit local mode. Refuse
inherited deployment settings and existing targets. Use disposable synthetic
databases only. Keep the process, disk and wall limits explicit. Start with
a 100,000-event engineering trial, then one million, then ten million only
where measured resources fit. Stop on insufficient space, incomplete evidence
or an unmet reserve. A hard failure is a result. Record a failed run without
a traceback containing a target or payload.

Build twice at each cut as in the existing development harness. Replace
all-table fetches with streaming iteration and bounded runs of sorted fixed
size digests when needed. Hash the same canonical, ordered list and check
its bytes against the old implementation on a small fixture. Close the
source before copying a quiescent SQLite database. Reclaim each private
clone when its worker exits. Preserve the seed until all jobs finish. Run
the measured stages in separate cold processes, with the existing queue,
purge, log and independent verifier checks. Count committed event rows,
not a sequence number, at every cut. Keep the registry profile separate.

The local machine is shared with other work and has 16 GiB of RAM. It
cannot qualify the proposed eight dedicated cores and 32 GiB profile.
The 1M and 10M paired latency trials, complete process-tree accounting,
pooled and high-cardinality controls, and six-hour and release soaks have
their own gates. Do not infer them from a local lower-cardinality run.

## The registry's verifier, 2026-12-15

`RegistryStore.verify` read each of its tables whole: every event, every row
of 16 kinds with `SELECT *`, every archive's bytes. It now reads, in the same
single snapshot (`hub/paging.py`, `hub/registry.py`):

1. the events by `seq`, 2,000 at a time, every column but `writer`;
2. each kind's rows by primary key (SQLite: by `rowid`, its order, since a
   text primary key may hold NULL there), 500 at a time, and of them the
   columns the mark declares (`COLUMNS`), never the live catalog's. A column
   added later leaves the old commitments verifiable. `SCHEMA` is where the
   columns are declared, and a test holds them to the mark's pin and to a new
   store's catalog, so one added to it raises the mark and is decided there;
3. the archives one at a time, hashed and, for `nul_bytes`, scanned;
4. the versions again, four columns, for their statements and archives;
5. the signed heads, 500 at a time (`check_history`, `hub/log.py`).

The answers, the first failure and the messages are the ones it gave before.
They were frozen on the whole-read code for 78 planted databases
(`tests/fixtures/registry_verify.json`) and are compared at page sizes 1, 2,
3, 7 and the default. Beside the column added later, two things differ. A database whose
text SQLite cannot decode used to raise always, and now raises only if no
earlier check fails first. Two rows that the chain would name alike, which
only names outside the grammar could be, used to count as one and hide the
other. The second is now a row with no chained event.

**What still grows with the history**, by name:

| Kept | One entry per | Holds |
|---|---|---|
| `_Chain.rows` | row the chain names | its key and newest SHA-256, until its kind is checked |
| `Evidence.sources` | submission, recall and deletion | agent, version, archive hash, digest, row hash |
| `Evidence.statements` | public statement | kind and subject |
| `Evidence.hidden`, `deleted`, `withdrawn` | unapproved claim, deleted or recalled version | its name |
| `_Archives.names` | held archive | its SHA-256 |
| `Walk` (`check_history`) | stream, key introduction and withdrawal | leaf numbers, notes, hashes |

None holds a payload, a row or an archive, but the first is proportional to
the rows. So memory no longer follows the bytes of the history, and still
follows the number of rows. A protected temporary index (ADR-0041, section 4)
would be needed to remove that, and is not built. One archive is held whole,
with its files unpacked when scanned (the archive limits bound both). Pages
are bounded by rows, not yet by bytes.

Measured on the registry profile at 10,000 events (seed 41, 192 archives),
on SQLite, on a shared machine at a load over 50, with `tracemalloc`:

| Most Python memory held | Before | After |
|---|---:|---:|
| `verify(nul_bytes=True)` | 33.4 MB | 12.8 MB |
| of it, without `check_history` (`nul_bytes` off) | 24.7 MB | 3.9 MB |
| `check_history` alone | 12.7 MB | 12.7 MB |

`check_history` sets the peak now: one page of 4,096 leaves with their events
(`core/log/tiles.py`, `PAGE`). Processor time was the same (0.57 s and
0.54 s). The answer and the head were the same.

Statements by stage there, the same on SQLite and Postgres
(`uv run python -m tests.support.verification_plan --profile registry --backend sqlite`):
events 6, rows 27 over the 16 kinds (the versions' second pass with them),
archives 193, signed heads 1, the log's walk 45, other 7. An archive costs a
round trip of its own. At 5 ms from the database, 100,000 archives would add
over eight minutes, so the 300 s budget needs batches by bytes first.

The one million and ten million event gates were not run.
