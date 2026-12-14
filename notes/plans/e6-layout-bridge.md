# E6 phase 1 layout reader

Local synthetic evidence, 2026-12-12. The implementation started at `80f416f8`. The design
and phase 0 evidence were read at `92848494`. The red tests are in `5753559a`, the reader
in `83075b28` and the additional manifest corruption control in `2a1fc5b6`.

## Scope

Engine `/5` and registry `/4` remain the writers. New stores use layout zero. An absent layout
row and a canonical explicit `0` both require the exact catalog of the claimed writer.
The bridge never writes a layout row. It introduces no expansion, activation, producer,
policy change, new wire format, deployment change, pin update or baseline update.

A cold open verifies the physical catalog before any schema change. An equal mark returns
without DDL. A verified older store still opens under `NotMigrated` until the named step
runs. Only that step uses the pre-migration objects to select the released additions. New
stores keep their existing DDL, fence, first rows and mark. A missing or damaged shared
rate table cannot be repaired by creating the other store. A SQLite file in rollback
journal mode is checked before switching to WAL, then checked again under the writer lock.

The migration driver reads both layouts in one read-only snapshot. A mismatch prevents
either upgrade. Diagnostics name expected missing or changed objects and count unexpected
objects without echoing arbitrary identifiers, DDL or marker values. Successful CLI output
is unchanged. The internal `StoreState.layout` records the revision found, or `None` for
an absent store. The two actual migrations retain their separate transactions and locks.

## Catalog evidence

The first reader's `src/mendari/core/layouts.json` had SHA-256
`1cff0c827e5e9b93eb0805209d3420caf64ab4120a53bf7de54798f857ea9218`.
The [reader with the queue indexes](#queue-layout-recognition) keeps each of those 18 catalogs.
Each writer entry stores changed or additional object hashes from the preceding writer
in that family. The complete map is hashed as sorted compact JSON. The reader checks
the file hash and every reconstructed digest, then exposes immutable mappings. No runtime
reader imports tests or derives a baseline from a database it is about to open.

| Store | Writer marks in order | SQLite object counts | Postgres object counts |
| --- | --- | --- | --- |
| Engine | 1, 2, 3, 4, 5 | 79, 81, 82, 85, 91 | 184, 189, 190, 197, 214 |
| Registry | 1, 2, 3, 4 | 25, 26, 29, 38 | 74, 76, 83, 103 |

SQLite fingerprints the stored table, index and trigger definitions. It preserves quoted
literals while normalizing table whitespace that differs after historical column additions.
Table constraints account for SQLite's internal autoindexes. Postgres checks column order,
types, defaults, identity and generation, constraints, index definitions and validity,
sequences, trigger enablement, function bodies and other catalog objects in the current
schema. Schema spelling is removed from index and trigger qualification. The census is in
the existing Postgres opening pipeline. It accepts at most 512 objects, bounds metadata
values at 64 bytes and SQLite definitions at 16 KiB. Mounted catalogs split by the owning
table's `hub_` namespace, with `rate_limits` and its dependencies checked for both stores.
The checks are intentionally strict. Additional objects in a managed schema can cause
refusal. The tested Postgres profile is 16.16 on musl.

All 12 cached wheels in `tests/support/older.py` matched their pinned SHA-256 values and
the corresponding installed Mendari files. Each wheel created an independent engine and
registry on each backend. Catalogs at a given writer mark agreed. Registry `/4` comes
from the candidate. Its independent SQLite pin, the other six existing SQLite pins and
the two released `/1` DDL fixtures were checked separately. The 0.5.0 raw SQLite catalog
and fence hashes also matched the phase 0 index at `92848494` for both stores.

## Trials

The initial run of the equal-mark, paired preflight and disguised older-store cases had
30 failures on the two databases. It accepted damaged catalogs and allowed an engine
upgrade beside a broken registry. Further negative trials caught wrong-kind objects,
an orphaned shared table, persistent journal-mode changes on rejection and quoted
Postgres schema names.

The named wheel migrations took one mounted store pair from 0.1.2 through 0.2.1, 0.3.0,
0.4.0 and 0.5.0 on each backend. Each historical catalog was read and the rows compared
before the next step. A real 0.5.0 publication and withdrawal went through the current
registry migration. The old chain prefix and bridge position matched. Exactly one public
publication and one withdrawal were appended and a second run changed nothing.

Only the tests supply a layout-one manifest for an index on `decisions.held_from`.
The installed allowlist refuses it. The test reader requires the exact index and marker.
The actual 0.5.0 writer cold-opened both synthetic templates. The inert index allowed
the insert. Adding a required column without a default caused SQLite `IntegrityError`
and Postgres `NotNullViolation` for that column, leaving zero decisions and events.

## Reproduction and results

Use an isolated project Postgres container from `tests/baselines/postgres.json` and temporary
schemas. Check the loopback port owner before setting `MENDARI_TEST_DATABASE_URL`. For the
round-trip run and pooled recheck, point `MENDARI_TEST_POOLER_URL` at a dedicated PgBouncer 1.26.1 in
transaction mode in front of that test server. Use an already verified local
`MENDARI_OLDER_CACHE`. The test commands used `-n0`. Counts overlap across runs.
Skipped cases are excluded from the pass counts.

```sh
uv sync --offline --frozen
uv run --offline --frozen pytest -n0 tests/test_layout_bridge.py tests/test_layout_manifests.py
uv run --offline --frozen pytest -n0 -m older tests/test_layout_releases.py
uv run --offline --frozen pytest -n0 -m older tests/test_older_registry.py tests/test_older_releases.py
uv run --offline --frozen pytest -n0 tests/test_restore.py
uv run --offline --frozen pytest -n0 tests/test_round_trips.py
uv run --offline --frozen pytest -n0 tests/test_sqlite_connections.py tests/test_store_busy.py \
  tests/test_readiness.py tests/test_held_texts.py tests/test_verify_complete.py
uv run --offline --frozen ruff check src tests scripts
uv run --offline --frozen ruff format --check src tests scripts
uv run --offline --frozen mypy src tests
uv run --offline --frozen lint-imports
```

- All 176 focused reader cases passed on Python 3.12.12 across both databases. The
  focused coverage run reached every changed executable line in the four runtime
  modules. Both new reader modules had 100% line and branch coverage. Python 3.11.14
  and 3.13.8 each passed 91 SQLite and pure cases selected with `-k 'not postgres'`.
- All six new published-wheel cases passed. The existing older-release tests passed
  105 cases and skipped the SQLite variant of a Postgres row-lock trial.
- All three restore checks passed, including the actual dump and restore. All 72 direct
  and pooled round-trip checks passed. The SQLite connections, busy, readiness, held-text
  and verification group passed 293 cases with 13 skips.
- Ruff, formatting, mypy (754 files) and all nine import contracts passed.

```sh
uv build --offline --out-dir var/e6/rebuilt
python3 scripts/check_sdist.py var/e6/rebuilt/*.tar.gz --wheel var/e6/rebuilt/*.whl
UV_PROJECT_ENVIRONMENT="$PWD/var/e6/wheel-venv" uv sync --offline --frozen --no-dev --no-install-project
uv pip install --offline --no-deps --python var/e6/wheel-venv/bin/python var/e6/rebuilt/*.whl
var/e6/wheel-venv/bin/python -I - <<'PYTHON'
from mendari.core.layout import manifests
assert len(manifests()) == 18
PYTHON
```

The sdist and its rebuilt wheel each passed the 343-file inventory. No packaging edit
was necessary. A fresh runtime-only installation under `python -I` imported from the
installed wheel with no test package. It recognized 52 standalone catalogs (12 releases
and this checkout, two stores and two backends). On both backends it created and verified
mounted stores, then rejected a missing registry index on check, migration and direct
open and left that index absent.

## Integration results

An equal mark with missing objects now requires refusal and an unchanged
catalog on a second read. The Postgres timeout test holds the metadata table
exclusively. It still requires a lock timeout at ordinary open with both an
application bound and only a role bound. The counter test uses a complete
historical /2 catalog on direct Postgres and PgBouncer. A separate negative
control refuses changing the version label alone. All five formerly failing
cases passed. Both layout readers have generated parser checks.

The cold-open query now checks definitions, constraints, sequences,
function bodies and triggers in addition to table and index names. On
Postgres the mounted catalog returned 313 objects, with 31,741 bytes of
field values before protocol framing. Engine alone returned 214 objects
and 21,630 bytes, registry alone 103 and 10,497 bytes. Six warm reads on
a shared host at load 37 to 39 took 11.54 to 28.59 ms mounted, 11.86 to
25.69 ms engine only, and 4.12 to 33.23 ms registry only. Postgres computes
definition digests on the server. Each object remains a separately counted row.

The four measured Postgres opening row ceilings now reflect these checks.
An ordinary open of a mounted engine or registry read 314 rows including
metadata, up from 91 and 38 respectively. The schema-changing opens read
297 and 303 rows, up from 90 and 43. The pipeline still makes one round trip
on open. No decision or other ordinary write gains a read or a write.
Statement and parameter limits are unchanged. These local observations
cannot establish a hosted cold-start budget.

## Original integration conflicts

The regression run below used direct Postgres and SQLite. It produced 644 passes,
44 skips and four failures. A recheck of the same three tests with PgBouncer enabled reproduced all four
and exposed the same counter fixture conflict through the pooler, for **five failing
cases**. The SQLite variant of the Postgres lock test skipped. The three existing test
files were outside this checkout's assigned edits and were left untouched.

```sh
uv run --offline --frozen pytest -n0 tests/test_migrate.py tests/test_schema_baseline.py \
  tests/test_registry_migration.py tests/test_writer_fence.py tests/test_writer_pin.py \
  tests/test_bounds.py tests/test_counter_isolation.py tests/test_read_only_commands.py \
  tests/test_failpoints.py tests/test_lock_ratchet.py tests/test_client_bounds.py \
  tests/test_lock_tables.py tests/test_connection_budget.py tests/test_packaging.py \
  tests/test_vocabulary.py tests/test_public_tree.py
```

- `test_bounds.py::test_an_open_makes_what_a_current_schema_lacks` expects automatic
  replacement of `rate_limits_expiry` on SQLite and Postgres. The bridge refuses both.
- `test_migrate.py::test_an_open_that_migrates_nothing_and_waits_too_long_is_not_said_to_be_the_migration`
  expects an index rebuild to wait for a Postgres writer. The reader diagnoses the missing
  `decisions_created` before DDL. The metadata-lock timeout case in `test_client_bounds.py`
  still exercises a non-migration lock wait.
- `test_counter_isolation.py::test_a_store_not_migrated_has_no_counters_and_writes_none`
  changes only the engine mark to `/2` on a `/5` catalog. The reader refuses this mismatch.
  The historical fixture `downgrade(target, "engine", to=2)` opens under `NotMigrated`
  and refuses a counter write in the new tests. A separate trial repeated the old test's
  counter assertions with that fixture on direct Postgres and through PgBouncer. Both
  runs had no counter or unchained pools, refused all writes and left every row intact.

This evidence covers the phase 1 reader. The full default and predecessor
source suites, an actual expansion, activation, rollback, recovery, production readiness
and release gates remain separate work. No live deployment was contacted or changed.

## Queue layout recognition

The compiled catalog now has SHA-256
`867d96a657de07d3924c1953a9f55e1a451e899893b648147a636e52a0a37c15`.
It adds a single accepted revision of engine `/5` for each backend.
SQLite has 93 objects and Postgres 216. The [two index
definitions](../../tests/support/queue_layout.py) exist only in disposable
fixtures. The runtime knows the independent fingerprints. It verifies the
complete catalog, including the old writer fence, before selecting a query.
A separate Postgres serving connection must see the same catalog as the
direct opening before this path can run.

Initial creation and named writer migration leave layout zero. A preflight
on either recognized current layout preserves it, including in a paired
plan. A changed layout invalidates the previous plan. No open creates an
index, installs an expansion marker or activates a later writer. No registry
catalog changes. Existing SQLite readers that opened before the indexes were
present can continue with their original query.

The [queue tests](../../tests/test_queue_pages.py) compare complete ordered
pages with feedback, tied priorities, multiple owners, outcomes and offsets.
Only an explicitly scoped pending query on revision one uses the new path.
An empty organization with a common agent now needs one ordered index seek
before and after SQLite statistics collection. The old mark, missing or
altered index and incompatible required-column controls remain separate.

The six [released-writer cases](../../tests/test_layout_releases.py) passed
on synthetic SQLite and Postgres. The real 0.5.0 writer could insert a
decision into a prepared template. Adding a required column prevented it.
This is a focused compatibility check. Shipping an expansion still needs the
released bridge's own fixture suite, write overhead and rollback checks.

### Direct and serving connections

A full Postgres agent ID could fit the existing agent index yet exceed
the server's 2,704-byte B-tree item bound when combined with the owner,
priority and sort columns. A valid 2,544-character identifier with a
251-character owner produced a 2,888-byte entry. The prepared Postgres
agent index now uses the first 256 characters. The reader also compares
the full identifier. Two identifiers with the same long prefix both
inserted and returned only their own rows. SQLite uses the full ID.

On the pinned Postgres 16.16 server, the [plan
checks](../../tests/test_queue_layout_postgres.py) used 8,192 disposable
projection rows. All 36 pages matched on each of direct Postgres and
PgBouncer. A reader opened at layout zero continued to return the original
page. Analyzed sparse and empty owner queries used an owner index without
temporary writes. These fixtures measure query paths, not chain validity.

With a separate DDL URL each writable open checks the serving catalog
before the direct connection acquires the schema lock. This adds one
fresh serving connection per store. One read-only pipeline sends the
bounds, catalog and metadata queries and commit together. A failed
pipeline cannot supply a catalog. Compare both layouts before touching
the schema, in either direction. Use paired preflight to establish that
the targets share a live database and schema. Catalog equality alone is
insufficient.

For each store in the mounted pair, measured layout zero opening reads
were 314 rows on each connection. Revision one had 316 rows on each,
exactly two more index definitions. The read-only serving check cost one
wire turn, counted separately. The direct open still used one opening
turn and one commit with zero statements between them. Connection setup
is separate. Only the two current-store opening row ceilings move from
314 to 316. The schema-changing ceilings and all ordinary request,
statement, parameter and byte ceilings stay unchanged.

### Complete startup over separate URLs

The [eight cold opens](e6-trials/cold-mount.json) at `a92963cb` used the
synthetic engine and registry in a disposable Postgres 16.16 database.
Each combination of layout zero or one, direct or PgBouncer serving URL
and startup migration off or on ran once. A second URL went straight to
Postgres. Both stores were already current. The measurement spans
`create_app` with the three synthetic agents from `tests.support.log_http.minis`,
registry enabled and pool size one. It excludes lifespan, live credentials
and deployment setup. Each URL went through a separate local counting
proxy without an added delay. Authentication messages are counted separately.

| Startup migration | Serving exchanges | Direct exchanges | Serving connections accepted | Direct connections accepted |
| --- | ---: | ---: | ---: | ---: |
| Off | 14 | 4 | 8 | 2 |
| On | 19 | 9 | 9 | 3 |

All four observations for each row had the same exchange counts. With
migration on, the additional five exchanges per path include the paired
target witness and checks before either store opens. The store constructors
then verify their own snapshots under their schema locks. The observed
times on a shared machine ranged from 596 to 2,381 ms. These are individual
local observations. They cannot establish a bound on hosted cold starts.
