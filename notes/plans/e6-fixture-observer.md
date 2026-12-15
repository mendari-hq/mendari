# E6 fixture accounting in a private SQLite trial

**Statement 8 remains open.** On `8c539d92`, the development tree is 0.5.1 with
engine `/5` and registry `/4`. This experiment uses that tree's current catalogs.
The published `v0.5.0` predecessor has engine `/5`, registry `/3` and no layout
hook. Its ordinary-suite evidence and the separate two-node template trial keep
their original meanings. Nothing here runs that tag or supplies it a fixture.

## What the observer can count

Only `capture` in `tests/support/e6_fixture_observer.py` starts a trial. It creates
a fresh private folder, writes the tiny synthetic module supplied by the test and
runs just that module with serial pytest, no conftest, no plugin autoload and no
cache provider. Each launch uses the current Python with `-I -B`, this checkout
first for imports, a scratch home and temporary directory, and no inherited project
settings. The runner executes trusted local test code without a sandbox.

The observer temporarily wraps Mendari's `SqliteBackend.__init__` and, during
each constructor, `_read_schema` in the participating process. It records an
attempt even if the test catches a refusal. It reads the opening connection inside
its transaction before schema DDL, then the backend's snapshot after initialization.
The additional reads affect timing. A preliminary check and the locked check must
agree and count as one store open. Sessions, connection pooling and raw SQLite
connections have different counts.

Each successful event records the test, phase, process, position, store, target, read-only
flag, prior file existence, outcome and both catalogs. The catalog covers the
whole database, including both mounted stores. The comparison uses the exact
union of revision-zero object hashes in the installed SQLite manifests, each
writer mark, the absence of a layout row and both applicable trigger hashes.
The observer checks SQLite's main database and matches a digest of device and
inode across reopens. A fixture file must have one link. Two distinct names
cannot share an observed file identity. This catches an identical copy
substituted at the same path. It cannot prove continuous ownership, rule out
inode reuse or detect an in-place data change. Each memory constructor has
a separate process-local ordinal and an explicit memory flag. A real filename
such as `:memory:1` remains a file. No application rows, SQL definitions or
absolute paths enter the report.

## Measured positive case

The three synthetic node IDs have the prefix `test_sample.py::`. All three must
pass setup, call and teardown. The fixture names describe setup calls observed
for that node. The database events include teardown work.

| Node | Process and phase | Observed opens in order | Physical object counts before and after |
| --- | --- | --- | --- |
| `test_memory` | Worker call | Independent engine and registry memory stores | 0 → 91 and 0 → 38 |
| `test_file` | Worker setup in `shared` | Create the engine file | 0 → 91 |
| `test_file` | Worker call | Mount registry, reopen engine | 91 → 127 and 127 → 127 |
| `test_file` | Explicit `e6_child` call | Reopen registry read-only, create engine in memory | 127 → 127 and 0 → 91 |
| `test_file` | Worker teardown | Reopen registry | 127 → 127 |
| `test_pure` | Worker | Declared no database | No open |

That is **eight store opens**, six in the worker and two in one child. Five
refer to the same file. The other three are separate memory databases. The
engine and registry share two catalog objects. A separate ordinary-fixture
control mounted registry first, then engine, copied the closed file and observed
127 objects before the first engine open. Omitting the copy still passed the
tiny application test. Reconciliation rejected it.

In the positive case each process reported **229 Mendari modules and four
modules under `tests`**. The report retains the union of sampled module names and
resolved checkout-relative origins for `mendari` and `tests`, including the observer's
own imports. Samples are taken at scope boundaries, test starts, phase reports,
store attempts and returns, and child launches and returns. This does not trace
every import operation or establish the bytes loaded. The negative child imported
an identical copy of `mendari/__init__.py` under a different local root, with the
same version and the correct `mendari.core.db`. Reconciliation rejected its source.

## When evidence is incomplete

The test owns an ordered inventory of nodes, opens and child positions. A launch
creates an obligation before starting the child. Its PID and unique ticket must
match the report. Both processes need a completed observation, a normal return
from the scratch entry point and an independent integer zero from the launcher.
A missing child report fails even when the child created a database and exited
successfully. A child that called `os._exit(0)` after its observation block left
a completed report but no return marker. A test that exited with 0 or 17 left a
partial report. None qualifies. Crashes can also leave truncated files. Discard
the run and use a fresh directory.

The prototype requires exact no-DB IDs and a separate list of (node ID, reason)
pairs. The only implemented reason, `absent`, covers the deliberate creation of a
missing store, including mounting a missing peer. The expected event sequence
still applies to every open in that test. A pre-existing zero-byte file fails a
missing-file expectation. Duplicate, extra, stale or unsupported exceptions fail.
No case becomes exempt because it failed, skipped or produced no report.

An explicit `sqlite3.connect` control made a file with zero observed store
constructors. The case stayed unclassified and failed reconciliation. The
observer cannot discover an arbitrary descendant, raw connection or import
that begins and ends between samples. It cannot disprove an incorrect no-DB
declaration. A child report covers only its explicit block. Fixture names and
the module inventory are diagnostic, with required store modules and observed
origins checked. Reports from trusted scratch programs provide no independent
attestation against forged evidence. No concurrent, multi-worker or PostgreSQL
behavior is established.

## Prepared SQLite trial

At `cdac80df`, [four cases](../../tests/test_e6_prepared_fixtures.py)
cross the two store creation orders with the current layout and a
test-only engine layout containing one additional index. Each case
checks six opens in the worker and three in an explicitly observed child.
The writer versions stay at engine `/5` and registry `/4`.

The [template helper](../../tests/support/e6_prepared.py) verifies the
closed source and copies it into two private files and fresh memory
connections before the first opening read. The first file accepts an
engine hold and a registry claim. The child sees two engine events and
four registry events. The second file and freshly seeded memory stores
start with the original counts. Both chains verify and the source file
keeps its digest. The reader at that pin rejected the extra index.

The newer fixture at `a32d6e76` now uses both scoped queue indexes instead
of installing a substitute manifest. Its four cases pass on the candidate
with the [compiled layout](e6-layout-bridge.md#queue-layout-recognition).
They cover 36 opens, including 12 in memory, and recheck each file with a
read-only application open. The unrecognized revision and the same bytes
declared as layout zero are both refused.

This checks preloading in the synthetic cases only. The compatible
predecessor must still own the fixture inventory, reader and hooks.

## The whole-suite hook

[`tests/support/layout_hook.py`](../../tests/support/layout_hook.py) runs this tree's whole
default suite on a catalog another release made. It is the part the predecessor must own, so
it counts as evidence only from the first release that ships it. `v0.5.0` and `v0.5.1` do not.

```sh
uv run python -m tests.support.layout_hook --revision 1 --out "$evidence/queue.json"
MENDARI_TEST_LAYOUT="$evidence/queue.json#<sha256 it printed>" \
  MENDARI_TEST_LAYOUT_REPORT="$evidence/queue-run.json" uv run pytest -n 4
```

Revision 0 is the catalog this tree makes and 1 adds the [queue
layout](e6-layout-bridge.md#queue-layout-recognition). With `MENDARI_TEST_DATABASE_URL` set
the template holds the Postgres catalog too. `--broken` adds a required column no writer
fills, the negative control. Without the first variable the module is never imported.

- A template is DDL, marks and the hash of each object, never code. The hook makes a store
  from it only where there is none yet, in the SQLite file, the store's own memory connection
  or the Postgres schema, before the store's first reading. What was made must be the
  catalog the template declares.
- Each reading of a catalog by a store is compared with the template. The report keeps the
  digest of each catalog found, its writer marks, its triggers and the number of readings, and
  for each node its opens, the stores made for it and the Python processes it started.
- Each collected node is in one cohort. Those that need an older, damaged, absent or exact
  catalog, or start a Python process, are named with a reason in the [reviewed
  inventory](../../tests/support/e6_fixture_inventory.py) or
  [`layout_cohorts.json`](../../tests/support/layout_cohorts.json). The hook makes no store for
  the first four. An open on any other catalog, a name collected no longer or twice, and a
  named node that does not do what its cohort says each fail the run.
- A skipped node that opened nothing is counted as `not-run`, not as a test without a database.

Outside its reach: a Python child runs on the catalog it makes itself and its opens are not
reported, and a connection a test makes with `sqlite3` or `psycopg` directly is no store's
open. The exceptions in `exact-schema` (the data-lifetime inventory above all) say what a
reader of a new layout must review before that layout is released.

@@HOOK@@

## Next integration steps

1. Ship the inert observer API, approved fixture inventory and child entry points
   **in a compatible bridge release**. Bind them to the published predecessor
   tree and default collection. Review raw-driver users, test subprocesses,
   module/session fixtures, intentional failures and no-DB cases there. Decide
   how to prove historical, deliberately broken and exact-pin cases separately.
   The lists in this test model ownership only. Never let the candidate choose
   exemptions or retrofit a hook onto `v0.5.0`.
2. In that release's own fixture code, prepare verified private file copies
   and copy a verified snapshot into each fresh memory connection before the
   opening read. Require the proposed layout, exact writer and fences on every
   ordinary open. Keep exception fixtures intact. Exercise both mounting orders,
   isolated PostgreSQL schemas and a deliberately incompatible template.
3. Join events to the ordinary runner by run, worker, full node ID, phase and
   launch ordinal. Bind child reports to that launch, reconcile final command
   returns as in `17beeccb`, and compare ordinary and expanded runs against the
   same inventory, results, skips and warnings. Require catalog and chain evidence
   around actual writes. Keep unaccounted launches or opens as gaps. Until a
   published bridge runs that full comparison, expansion and removal stay open.

## Reproduction

The initial tests in `c5f10f1f` failed collection until `23714949`. The file
controls in `ca78aa15` exposed two false passes, fixed in `a957fce7`. Tests in
`d6382e4f` caught an unrecorded path refusal and a child exiting after its report.
The fixes are in `eb3a460e`.

On Python 3.12.12 with cached dependencies, one outer xdist worker passed
35 focused tests twice. After checking identity within each run, the two positive
reports matched with only PIDs, launch tickets and file IDs removed. Importing
the helper alone left SQLite, the launcher, tracing, environment, Python path and
Mendari entry points unchanged. Ruff lint, formatting and mypy passed for both
Python files. The local run used a read-only dependency environment with this checkout
first, a clean per-command environment and temporary caches. Equivalent commands
from a synced checkout with no database settings are below.

```sh
set -- tests/support/e6_fixture_observer.py tests/test_e6_fixture_observer.py
uv run --offline --no-sync pytest -n1 --dist=loadfile -p no:cacheprovider "$2"
uv run --offline --no-sync ruff check "$@"
uv run --offline --no-sync ruff format --check "$@"
uv run --offline --no-sync mypy --explicit-package-bases "$@"
```
