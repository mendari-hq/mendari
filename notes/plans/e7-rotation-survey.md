# E7 read-only rotation survey

This implements the survey part of [E7 section 3](e7-organization-data-and-scale.md#3-key-migration-and-fault-matrix)
against `2d90a6c5`. It changes `AuditStore.phi_check(*, batch=500)`, used by
`mendari phi rotate --check`. Rotation writes, their batch and lock rules,
the writer's `unopenable` list, schema, indexes and marks are unchanged.

## The result

The survey takes one long reader snapshot. Sizes, values, reference checks,
key marks and hash epochs all come from that cut. A concurrent commit can
change the next survey. The survey takes no chain lock and creates no scratch
file or table. A database or key operation that raises `Unavailable` still
interrupts the check.

1. Visit kept inputs in decision ID order. Count each ciphertext, then its
   details only if the input opened. Failure of either produces one input
   failure naming the ciphertext's key. Recompute only hashes made under the
   current input hash key. Keep the existing record reader for older, deeply
   nested records and count hash epochs across **all** decisions, including
   those with no kept input.
2. Read candidate event payloads in sequence order. Parse the top-level
   `note_ref` in Python. The last mapping for a note ID wins, even across
   pages, sequence gaps or a change of event subject. This makes explicit
   the old map's replacement behavior in chain order. The old query had no
   SQL ordering guarantee. A reference with no matching kept sealed note
   contributes nothing here.
3. Visit kept sealed notes in ID order, including unreferenced notes. Count
   each once. Opening failures name the token key. Invalid base64 salt or
   a mismatch with the final reference reports `commitment`. Plain and
   erased notes remain excluded. Checking that references belong to the
   right event and that erasures are justified belongs to `verify(notes=True)`.
4. Check sealed datasets, present connection tokens and present sealed written
   bodies, in that order. Preserve each kind's associated data and timestamps.
   An empty family has no entry in `by_key`. Those three queries previously
   had no `ORDER BY`. SQLite follows table rowid order, including negative
   rowids and empty text IDs. Postgres follows the forward scan's order.
   An unordered scan has no promise of identical tie order across physical
   rewrites or different query plans.
5. Retain the first `CHECK_FAILURES_SHOWN` failures (50) while counting all
   of them. Keep exact per-key counts, newest times for noncurrent keys and
   per-epoch counts and date ranges. Only retirement marks for keys in the
   configured ring can affect the answer. Read those names directly.
   Readiness requires zero failures and a current key that is not retired.

## How the bounds work

Each size scan requests at most `min(batch, ROTATE_BATCH)` rows, currently
200. A nonpositive batch now raises `MendariError`. Zero could skip whole
checks and a negative SQLite limit could remove the bound.

Measure the encoded lengths of the large columns **before** reading their
values into Python. Group consecutive rows into reads of at most 1 MiB of
these columns, taking one larger row alone to make progress. An input's
ciphertext, details and joined decision record share the budget. Other scans
measure the event payload, note, dataset, connection token, written body or
decision record. Restore each batch's scan order after the indexed lookups.
Drop the value page before refilling, including event payloads before their
notes are fetched.

This byte budget measures the database encoding. On a newly created
SQLite database that is UTF-8. A pre-existing UTF-16 database can use a
different number of bytes for the same text, and the Python representation
can be larger in either case. The budget does not cap process RSS.

SQLite advances by the last key and replaces the initial bound on every
refill. Keeping both bounds allowed a seek to the start followed by filtering
of all earlier keys. A small `VALUES` list drives point lookups through a
`CROSS JOIN`. With statistics, a bare `IN` could scan history once per list.
Postgres uses transaction-local, forward-only cursors over keys and lengths
and correlated point lookups for each list of keys. All queries use the
existing reader connection and indexes. No page uses an offset.

There is no index from note ID to event sequence. For each event page,
look up its referenced notes by primary key and compare their commitments.
Only a provisional mismatch sets a bit. A later match clears it. Bits are
grouped into sparse 256-position words addressed by SQLite rowid or by the
Postgres tuple's block and offset within the single notes table. These
addresses are valid only inside the snapshot. The ordered pass opens notes
again so missing references, opening failures, invalid salt and the sample
order need no history of successful checks. A repeated reference can cause
another opening on each page that names it. No history scan is repeated
for each note page.

This bounds the value reads and failure sample. Memory can still grow with
the number of distinct reported key IDs and hash epochs, the configured
ring and the high-water number of words with unresolved mismatches. Clean
references need no persistent bit. Widely scattered mismatches can cost one
word and dictionary entry apiece. A late correction can replace the entire
first sample, so dropping provisional mismatches beyond 50 would be wrong.
Identifiers, timestamps, object and driver overhead, decoded values and a
single oversized row are outside the encoded-column budget. A long snapshot
can prolong WAL retention or delay cleanup of old row versions.

## Local evidence

The controls in [test_rotation_survey.py](../../tests/test_rotation_survey.py)
use small synthetic stores and one test worker. The SQLite cases include page
size one, a 201st reference correcting the last one on a full page, a
correction of all 50 initial failures,
sparse rowids, an intervening write, a record nested 1,200 levels deep,
encoded byte boundaries, query plans after `ANALYZE`, SQLite instruction
counts and weak references to values held during page refills.

On the fixture with nine inputs, 23 referenced notes on one decision, 120
unrelated events and three values in each optional family, at `batch=2`,
the largest result fell from 23 rows to two. Peak live tagged payloads and
commitments each fell from 23 to two. The extra size and value lookups took
96 SQL statements versus 25. On 91 failing inputs at `batch=3`, peak live
tagged input IDs fell from 91 to 53 including the returned sample. These
measure Python object lifetimes and statement counts, not peak RSS or elapsed
time.

An additional local comparison serialized complete answers from the original
and changed implementations over six synthetic SQLite stores (at most 89
events each), three key rings and six batch sizes (1, 2, 3, 7, 500 and
10,000). All 108 ordered JSON reports agreed. The repository's earlier-layout
fixture also reproduced the current and wrong-key reports at engine marks
1 through 4, leaving catalogs and rows untouched. These are reconstructed
layouts, without installation of any older wheel.

The integration run of `tests/test_rotation.py` and `tests/test_rotation_survey.py`
passed 63 checks on SQLite, the pinned PostgreSQL server and its transaction
pooler. Each Postgres path checked nine inputs, the optional sealed families
and 103 referenced notes. Correcting 50 commitments left 53 failures.
Batch sizes 1, 7 and 500 gave the same counts and ordered sample. After the
remaining corrections and an update that moved a note to another tuple,
the next snapshot reported zero failures at both tested widths. This
checks real cursor use and snapshot-local tuple addresses.

The strengthened direct and pooled controls counted exactly 13 input
values in the nine-row fixture, including its four details. In a separate
fixture a second writer committed a real synthetic decision and its review
between the reference and note passes. The running survey retained its
original one-decision hash epoch and note counts. The next survey saw
both decisions, their inputs and notes, and full verification passed.

The Postgres query plans, server memory, spills, snapshot duration under
load and large-population costs remain unmeasured here. This slice makes
no scale qualification.
