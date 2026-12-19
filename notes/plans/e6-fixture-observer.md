# E6 fixture accounting in a private SQLite trial

Version 0.5.2 was the first release to ship the [whole-suite hook](#the-whole-suite-hook),
for engine `/5` and registry `/4`. See the [published suite results](e6-previous-suite.md#version-052)
for its own runs. The predecessor is now [0.6.0](e6-previous-suite.md#version-060), whose hook
knows engine `/6` too. The original experiment below used the development catalogs
at `8c539d92` in December 2026. The original two-node trial and the earlier
ordinary runs provide historical context only.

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
it counts as evidence only from the first release that ships it. `v0.5.1` does not.

```sh
uv run python -m tests.support.layout_hook --revision 1 --out "$evidence/queue.json"
MENDARI_TEST_LAYOUT="$evidence/queue.json#<sha256 it printed>" \
  MENDARI_TEST_LAYOUT_REPORT="$evidence/queue-run.json" uv run pytest -n 4
```

Revision 0 is the catalog this tree makes and 1 adds the [queue
layout](e6-layout-bridge.md#queue-layout-recognition). With `MENDARI_TEST_DATABASE_URL` set
the template holds the Postgres catalog too. Without the first variable the module is never
imported.

- A template is DDL, marks and the hash of each object, never code. The hook makes a store
  from it only where there is none yet, in the SQLite file, the store's own memory connection
  or the Postgres schema, before the store's first reading. What was made must be the
  catalog the template declares.
- Each catalog check counts, including preflight, `migrate --check` and both reads
  when the serving URL and migration URL differ. The report links every test and
  fixture to its exact catalog digests, marks, triggers and read counts. The
  engine and registry share the rate-limit table and its indexes. The combined
  catalog counts each shared object once.
- Template preparation precedes the measured product open. The Postgres fixture
  uses a separate connection. Its round trips count as outside traffic even if
  another session on that thread is waiting for a lock. The lock check still
  counts the waiting writer's own reads and the nested store's catalog reads
  separately. [The nested-open test](../../tests/test_layout_hook.py) checks
  both at the same fail point used to change the database's protection mode.
- What a fixture wider than a test did, in its setup or its teardown, on any worker, counts in
  each test that used it. What nobody collected accounts for fails the run.
- Each collected node is in one cohort. Those that need an older, damaged, absent or exact
  catalog, or start a Python process, are named with a reason in the [reviewed
  inventory](../../tests/support/e6_fixture_inventory.py) or
  [`layout_cohorts.json`](../../tests/support/layout_cohorts.json). The hook makes no store for
  the first four. A `subprocess` node must start a child, and every catalog it observes
  must match the template. A reading of any other catalog, a name collected twice or
  a named test that no longer meets its classification fails the run.
- A name that no test has any more fails the default suite, with no hook:
  `tests/test_layout_hook.py` collects the files that hold named tests and compares.
- A skipped node that read nothing is counted as `not-run`, not as a test without a database.
- An open that ended before its catalog check is `unreached` where nothing could be read: no
  such file, a lock or a server that did not answer, a refused setting. Where SQLite says the
  file is damaged or is no database it is `unreadable`, and the test must be named: 22 cases
  of the command line's errors once passed as tests without a database.
- A name covers one case, not its whole test. The 16 queue pages and two read-only refusals
  that make no catalog of their own, and the two cold starts that stop at the schema's lock,
  were named with the other cases of their tests. They now run on the template.

**The negative control** (`--column`) adds a column this release does not know.
SQLite and PostgreSQL both refuse the new catalog at open, whether the column is
required or nullable. A second run uses a test reader that accepts the altered
manifest. Now the nullable column works, while the required column without a
default fails at the decision writer's own `INSERT`. The registry test passes
in every case.

**Child processes.** The 60 cases that once accepted a child-created database at
the original layout now require the requested layout. The mixed and soak tests
pass the same template reference to their fixture workers. Each worker opens
both stores and returns its observations on its own output pipe. A missing,
repeated or mismatched launch ticket fails the test. The command-line, MCP and
worker-exit tests share a prepared database with their child and reopen it to
check what survived. This preserves each command's own interpreter and environment.

Four further commands exposed the difference between seeing a launch and
seeing a store. Before changing the candidate fixtures, all four tests passed
with zero prepared stores and zero observed opens. They exercise the MCP
reader after an invalid message, the Vercel import, the load monitor and the
process-wide telemetry provider. The candidate now prepares the actual file
each command uses and reopens it read-only afterwards. A focused layout-1
run observed four preparations and eight opens. The MCP and telemetry checks
also verify the recorded decisions. The candidate matrix fails if a command
loses either end of that check. These changes do not retrofit the 0.5.2 tag
or count a parent read as a report from a child.

Two tests of the mounted fixture had eight launches and no catalog reports.
The candidate now checks the eight reports individually. Four workers
build both stores in two opening orders and two more verify separate
disposable copies. The last pair deliberately changes the registry seed
at the rebuild. Both workers must report before the parent refuses the
different registry. A worker must return the ticket for that call and
catalog evidence for both stores. A skipped test, missing worker or
single-store result fails [the matrix](../../scripts/check_layout_suite.py).
With both layout revisions the checks saw 12 preparations and 34 opens
across the eight workers. The bench command has no layout option.

**Limits.** Step 2 of [the previous release's own suite](e6-replay-upgrades-recovery.md#the-previous-releases-own-suite)
still requires an inventory of what other children read. Only the mounted fixture
workers report their internal reads. The hook sees launches through Python's
subprocess and multiprocessing interfaces, system shells and POSIX spawn.
It recognizes direct commands, common wrappers and scripts. A wrapper's options are
not listed, so a word after one is tried as the command and as a value. This can count
a child that is not there (`env -i docker python`) rather than miss one. A command held in an
arbitrary shell variable or started by a program in turn may be invisible. A
raw `sqlite3` or `psycopg` connection is outside the store observer, and so is a file that a
preflight, outside any open, finds is no database.

The exceptions in `exact-schema` (the data-lifetime inventory above all) say what a reader of a
new layout must review before that layout is released.

**Checking a report.** The collector compares the reported outcome of every test
against the independent pytest observation. It recounts each test's database opens
and catalog readings, including shared fixture dependencies, and checks both
the observed marks and the digests of the writer triggers. Repeated runs must
agree on the assignment of each test, its declared exceptions and its outcome.
Matching totals alone cannot establish this.

### Candidate checks in CI

On a pull request that changes the release version, database layout or layout
harness, `layout-scope` selects six full runs. For SQLite alone and for SQLite
with PostgreSQL and PgBouncer, `layout-run` uses ordinary fixtures, a revision
zero template and a revision one template with the queue indexes. The PostgreSQL
jobs enforce the lock limits and require the pooled migration test to pass.

Each runner records its collection before starting any worker. It checks every
worker exit and reconciles the raw layout report before uploading a summary.
The raw reports stay in temporary directories. The job `layout-compare` requires
all six summaries for the same commit and test inventory. On each database it
compares every test's phases and skip reasons by digest. The two template runs
must also agree on which tests used each fixture class.

To reproduce this from a clean checkout, set the two loopback URLs described
in `CLAUDE.md` for the disposable test database and its pooler. Each run gets a
fresh output file outside the checkout.

```sh
set -eu
out=$(mktemp -d)
for backend in sqlite postgres; do
  for mode in ordinary 0 1; do
    uv run --frozen python scripts/check_layout_suite.py run \
      --backend "$backend" --mode "$mode" --out "$out/$backend-$mode.json"
  done
done
uv run --frozen python scripts/check_layout_suite.py compare "$out"
```

This comparison exercises the candidate. Only the [tagged predecessor
collector](e6-previous-suite.md) can establish what a published version did.

### Candidate results for 0.5.2

The [six runs and their comparison](https://github.com/mendari-hq/mendari/actions/runs/49747331351/job/153291829451)
passed on 16 December 2026. The [saved summaries](e6-trials/candidate-0.5.2/)
are the original JSON files from the six digest-checked CI archives. They name
GitHub's test merge `43b88a57`. Its tree `5045bac90bf902a204143736e832910832ecd60a`
also identifies the contents of the PR head `41a721a3`, the actual merge
`78deca90` and the annotated tag `v0.5.2`.

| Configuration | Passed per run | Skipped per run | Stores prepared per template | Opens on revision 0 | Opens on revision 1 |
| --- | ---: | ---: | ---: | ---: | ---: |
| SQLite | 21,644 | 5,154 | 7,498 | 15,389 | 15,388 |
| SQLite with PostgreSQL and PgBouncer | 26,640 | 158 | 12,317 | 26,317 | 26,316 |

All runs selected the same 26,798 tests. Ordinary, revision zero and
revision one produced identical per-test outcomes and skip reasons within
each configuration. The two templates had different catalog digests and
matched on assignments, declarations and cohorts. Each revision one run
observed one fewer open. The summaries do not identify that individual
open. The comparison requires agreement on coverage and behavior and
allows the number of opens to vary.

To check the saved summaries offline, pass the original test merge
explicitly. The command reads six files and runs no historical release.

```sh
uv run --offline --frozen python - <<'PY'
from pathlib import Path
from scripts.check_layout_suite import compare

evidence = Path("notes/plans/e6-trials/candidate-0.5.2")
for report in compare(evidence, "43b88a57d16b2b05b214262b403254a8a5b47a30"):
    print(report["backend"], report["mode"], report["passed"], report["skipped"])
PY
```

## Next integration steps

1. Ship the inert observer API, approved fixture inventory and child entry points
   **in a compatible bridge release**. Bind them to the published predecessor
   tree and default collection. Review raw-driver users, test subprocesses,
   module/session fixtures, intentional failures and no-DB cases there. Decide
   how to prove historical, deliberately broken and exact-pin cases separately.
   The lists in this test model ownership only. Never let the candidate choose
   exemptions or retrofit a hook onto a published release.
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
