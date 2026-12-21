# E6 previous-suite evidence

This is a test-only collector for [ADR-0040](../../docs/decisions/ADR-0040-replay-upgrades-and-recovery.md)
and the [previous-suite plan](e6-replay-upgrades-recovery.md#the-previous-releases-own-suite).
The collector runs the predecessor's own default tests twice. **The predecessor is now 0.6.0,
whose proof passed on 20 December 2026** ([the passing run on 0.6.0](#the-passing-run-on-060)),
every launch of a child process accounted for. Before it, 0.5.2's suite passed on the
`/5` revision 1 template (the two queue indexes), on SQLite and on the paired databases, in
one attempt that `verify` accepted ([the passing run](#the-passing-run)). That run did not show
what the child processes without a report of their own opened. Each child now reports that from
inside itself, and `verify` accepts a launch only by that report
([Child processes, observed from inside](#child-processes-observed-from-inside)). Four dispatches
with this check were made on 0.5.2 and none passed: one for lack of a record of who made a
copied store, one in `prepare` (run 50437997541), and two for races in 0.5.2's own tests
(runs 50438698989 and 50446952621, [the last](#the-last-dispatch-on-052)). With the rehearsal across
the mark made with both images signed ([one is](#the-signed-release-across-the-mark)), engineering
statement 8 has nothing still to hold. The results before it are under
[Ordinary predecessor observations](#ordinary-predecessor-observations).

| Source | Engine | Registry | Layout evidence |
| --- | --- | --- | --- |
| Tagged `v0.6.0`, commit `05a796d26751cf99997bf296b8240bc7e5f67bcc` | `/6` | `/4` | The pinned predecessor. Its hook knows revisions 0 and 1; `/6` has revision 0 alone. See the [tag inventory](#version-060). |
| Published `v0.5.2`, commit `78deca9089889ac4dfa856f52879fe4f69db2b14` | `/5` | `/4` | The first release with its own whole-suite hook. Its results are [kept as evidence](#version-052). |
| Published `v0.5.0`, commit `99732607858e146aa3134bd4bef9c67493974b1b` | `/5` | `/3` | No `tests/support/next_layout.py` in the tag. Ordinary predecessor fixtures only. |
| Published `v0.5.1`, commit `f5a3b8fce90e82dbf152132caff9f716568ad886` | `/5` | `/4` | It has `tests/support/next_layout.py` and checks its own layout, and no whole-suite hook. Ordinary predecessor fixtures only. |
| Local bridge dependency `4e61ad1d` | `/5` | `/4` | The bridge's layout reader and separate two-node SQLite trial do not change the tag's fixtures. |

The collector observes the newest release whose [contract evidence](../../tests/contracts/README.md)
was reviewed, currently 0.6.0. The
[existing trial](../../tests/contracts/README.md#comparison-and-layout-boundaries)
checks a baseline template and a deliberately broken insert separately. This
command accepts no test paths, marker override or fixture list. It accepts a template
(`--layout FILE#SHA256`, with `--ordinary SUMMARY`) only where the predecessor's own tag ships
[the whole-suite hook](e6-fixture-observer.md#the-whole-suite-hook). Earlier tags
without that hook can only supply ordinary observations.

## Parent run

Use only synthetic data and an offline host with the project's dependencies cached.
Start at the bridge root. Set `PREVIOUS` to a dedicated, clean, full-history Git
checkout already at `v0.6.0` with the annotated tag and a merge base with
`origin/main` or `main`. No part of its path may hold the word `private`
(so not macOS's `/private/tmp`): one of the tag's tests reads a report that names the
checkout, and refuses that word in it. The installation step prepares the tag's own editable
project and development dependencies. Omit that step if already prepared. Use
a fresh output directory for every invocation. No fetch or installation occurs
inside the collector.

```sh
set -eu
: "${PREVIOUS:?set PREVIOUS to the local v0.6.0 checkout}"
PREVIOUS=$(cd "$PREVIOUS" && pwd -P)
evidence=$(mktemp -d)
workers=2
printf 'Evidence directory %s\n' "$evidence"
unset UV_PROJECT_ENVIRONMENT VIRTUAL_ENV PYTHONPATH PYTHONHOME PYTEST_ADDOPTS PYTEST_PLUGINS
(cd "$PREVIOUS" && uv sync --offline --frozen --python 3.12)
uv run --offline --frozen python scripts/previous_suite.py \
  --checkout "$PREVIOUS" --workers "$workers" --out "$evidence/sqlite-ordinary"
cat "$evidence/sqlite-ordinary/summary.json"
```

The default strips database settings. To repeat with SQLite and Postgres together,
first verify ownership and the pinned image of a disposable Mendari test server.
Set `MENDARI_TEST_DATABASE_URL` for that server only. The optional flag allows
a direct `postgresql` URL to loopback by IP, an explicit port and database
`mendari_test`, without connection options. The tag checks the server and
creates and drops its own worker databases and temporary schemas. The URL is
never written to the evidence. No pooler setting is forwarded, so this command
skips the 347 tests that need one. `--pooler` adds a PgBouncer on loopback, named
by `MENDARI_TEST_POOLER_URL`, and the lock check, as candidate CI runs the suite.

```sh
: "${MENDARI_TEST_DATABASE_URL:?set only for the isolated project test server}"
uv run --offline --frozen python scripts/previous_suite.py \
  --checkout "$PREVIOUS" --workers "$workers" --postgres --out "$evidence/paired-ordinary"
cat "$evidence/paired-ordinary/summary.json"
```

Use `--workers 0` for serial execution. One invocation runs a serial
`--collect-only` inventory and two fresh full sessions with the requested worker
count. Each gets a temporary home, temp directory and pytest cache, and a four-hour
timeout. Only the observer is copied to scratch, and on a template the child recorder,
which a `.pth` file in the tag's environment loads for that session alone. The tag supplies pytest, its
plugins and configuration, the application, conftest, tests and fixtures. The
environment disables dependency downloads and strips inherited selectors,
credentials and pin-writing controls. The operator provides network isolation.

### Repeat on the proposed layout

Keep the same release checkout, lock, interpreter and worker count. Generate the
two templates using the candidate. Their checked digests name the exact DDL
and objects supplied to the tag. Nothing is applied to a deployment. The
SQLite-only template must be made without the Postgres setting. The layout is the newest this
tree knows at the release's mark (`newest` in
[check_previous_layout.py](../../scripts/check_previous_layout.py)): at `/6`, revision 0.

```sh
sqlite=$(unset MENDARI_TEST_DATABASE_URL
  uv run --offline --frozen python -m tests.support.layout_hook \
    --revision 0 --out "$evidence/sqlite-proposed.json")
paired=$(uv run --offline --frozen python -m tests.support.layout_hook \
  --revision 0 --out "$evidence/paired-proposed.json")
uv run --offline --frozen python scripts/previous_suite.py \
  --checkout "$PREVIOUS" --workers "$workers" --out "$evidence/sqlite-expanded" \
  --layout "$sqlite" --ordinary "$evidence/sqlite-ordinary/summary.json"
uv run --offline --frozen python scripts/previous_suite.py \
  --checkout "$PREVIOUS" --workers "$workers" --postgres --out "$evidence/paired-expanded" \
  --layout "$paired" --ordinary "$evidence/paired-ordinary/summary.json"
uv run --offline --frozen python scripts/check_previous_layout.py \
  --checkout "$PREVIOUS" --workers "$workers" --reports "$evidence" \
  --out "$evidence/verified.json"
```

The independent check rebuilds each summary from the raw phases and process
returns. It reads the published exception list in the tagged interpreter,
checks the installed layout manifests, matches the interpreter and installed
dependencies across all four cells and checks selected file, memory and
Postgres writes by their exact test ids. Both repetitions need complete
coverage. Keep all four inventories and all eight session reports.

The report distinguishes a process launch from a report of the child's
own reads. It counts a shared fixture once and names each affected test.
`unreported_launches` groups missing reports by the reasons declared in
the tagged tests. The count for a shared fixture belongs to one group
even if several tests depend on it through different paths. A test may
use several fixtures. Sum the launch counts and use the separate unique
node list to count affected tests. A declared reason alone cannot establish
what the child opened, so on a template each child also reports what it read, and `children`
beside these groups is what decides ([below](#child-processes-observed-from-inside)). These
checks do not authenticate the origin of copied files.

The independent wheel tests in [test_layout_releases.py](../../tests/test_layout_releases.py)
verify an interrupted and a complete return from layout 1 using a populated
database. They compare all rows across each layout change, compare the original
catalog after removing the two test indexes and marker, and check that a fresh
released process can extend both chains. No writer mark changes in this trial. *(0.5.2's, as
those tests stand at the tag `v0.6.0`.)*

## Reading the evidence

- `collection.json` records the controller's imports, module inventory, default
  node IDs in order, excluded IDs with their markers and pytest warnings. Every
  tagged test module must contribute a node. The 0.5.2 tree listed 621 test
  modules by filename, including 43 browser modules. This is a static inventory.
  The observer checks the tag's
  `writer_pin.whole_run` and accepts exactly the tag's browser, slow and older
  exclusions. A skipped or failed collection is an error.
- `run-1.json` and `run-2.json` record all phases by worker and node. Each local
  xdist worker confirms its imports, full collection digest, own results digest
  and status at session finish. The controller checks the union against the inventory.
  Xdist can send that status before all session-finish hooks return. A pluggy
  hook-call monitor captures both the final session status and the command
  result after the respective wrappers unwind. The controller and each
  local worker write both results to separate temporary files. A command
  returning zero cannot mask a session failure. A missing or out-of-range
  command result cannot be excused by a successful process exit.
  Separately, the controller retains the local execnet process handle and
  reads its exit code after pytest finishes. The driver records the controller
  process exit. Every command and process must report a successful exit.
  The controller waits for the workers' command channels to close before xdist
  terminates the gateways. All workers share one 60-second deadline for this
  phase. In a seven-second cleanup trial, starting gateway shutdown as soon
  as xdist announced the final test result interrupted the command after
  five seconds. The worker's OS exit was zero but its command return was
  missing. Waiting for command completion first produced all three zero
  statuses. A timeout or channel error still fails validation. The candidate
  CI log names each expected worker and its session, command, process and
  initial status without printing test data or exception messages.

  The collector separately gives its local processes 60 seconds to exit
  after gateway shutdown. In a controlled run with 12 seconds of interpreter cleanup,
  xdist's default 10 seconds caused execnet to kill the worker after pytest
  returned zero. The longer grace let that worker exit normally. This does not
  change test deadlines, the outer four-hour limit or the required exit status.
  The local process handle depends on the locked execnet transport. A
  different transport with no observable return cannot qualify.
  A missing worker, duplicate node, missing phase, failure, unexpected xfail,
  no passes or nonzero exit prevents a summary. An interrupted run may leave
  diagnostic files. Never reuse their directory.
- `failures` in a run's own report names each failed phase, up to 100: worker,
  node, phase, the exception's type and at most 4,000 characters of the end
  of pytest's text. The test database's password, URLs, PEM keys, long random
  values and credentials printed as a name and its value (`name=value`, a JSON
  member, a header line or a pair in a header list) are removed first. A secret
  written any other way can remain, for example in a sentence ("the token is
  abc") or under a name that does not say what it holds. The observer reads pytest's finished report, so no test
  sees a difference, and neither a comparison nor `summary.json` uses the
  field. It suits synthetic data only.
  The reports made before this, every local one of 16 December among them,
  lack it.
- `summary.json` is written only after both runs agree on source, collection,
  every node's phases, skip reasons and pytest warnings including multiplicity.
  Work can move between workers. A skip counts separately from a pass. Skip
  reasons and warning text are SHA-256 digests of JSON strings. Raw test output,
  tracebacks and environment values are omitted. Python warnings filtered or
  caught inside tests and terminal-only notices are outside this observation.
- A summary means repeatability on those fixtures. Review the skipped IDs even
  when stable. The driver rechecks the Git tree and tracked bytes between sessions,
  the tag, lock and changelog against the pinned history. The controller and workers
  check the local interpreter, loaded application and test module paths, version,
  writer marks and locked runner versions. A digest of installed names and versions
  detects changes across sessions. It cannot attest dependency bytes or prove the
  origin of copied reports. Arbitrary test-launched subprocess imports, release
  signatures, wheel and image provenance are unverified.
- An ordinary run has no per-open catalog, trigger, chain, no-DB or exception census.
  In-memory, file-backed and Postgres stores use whatever each predecessor test
  normally creates. The real expansion, its negative control, rollback and
  separate older-release, browser, slow and site runs still need their own evidence.

## Ordinary predecessor observations

Two runs of the actual `v0.5.0` source with direct Postgres enabled
reported 16,177 passes, 288 skips, 658 deselections and no warnings
each. The earlier observer recorded the same result digest twice,
`e27f6187cf9438f8ec9f799afea15236d9276f4c5a4dd865b3e908aeee9f1f7b`.
It did not independently capture the final worker process status.

The stricter collector refused a later run. One worker returned −9 at
the process boundary even though its pytest command reported zero.
The following attempt stopped after collection. No completed pair
of 0.5.0 met the stricter evidence requirement. The ordinary runs use
registry `/3`. The [prepared SQLite cases](e6-fixture-observer.md#prepared-sqlite-trial)
exercise a separate development reader at registry `/4`.

### Version 0.5.1

The 2026-12-15 runs used the annotated tag `v0.5.1` at `f5a3b8fce90e82dbf152132caff9f716568ad886`,
Python 3.12.12, pytest 9.1.1 and pytest-xdist 3.8.0. Each row is a pair of fresh
sessions. Each session selected 24,176 tests, deselected 718 and recorded zero
warnings. Each worker and the controller reported success at session finish,
command return and process exit. Recomputing each summary from its inventory and
both raw reports reproduced all three summaries exactly.

| Databases | Workers | Passed per run | Skipped per run | SHA-256 of results |
| --- | ---: | ---: | ---: | --- |
| SQLite | 3 | 19,361 | 4,815 | `846b700af0a610c89fc346b132edf3d26fbab9366eb37858d93309200e3e73ce` |
| SQLite | 4 | 19,361 | 4,815 | `846b700af0a610c89fc346b132edf3d26fbab9366eb37858d93309200e3e73ce` |
| SQLite and direct PostgreSQL | 4 | 23,764 | 412 | `b34cdaa76a095300007944412184a95088456b52a48c716ea0954bc12912ef3e` |

All three inventories have SHA-256
`e8b5123df29b71a4920781b63333a3456a1342d41d7a94a8a2332abca5b1f908`.
The counts exclude incomplete attempts and runs rejected under load. These runs
establish repeatability on the release's own databases. Only a tag that includes
the [whole-suite hook](e6-fixture-observer.md#the-whole-suite-hook) can supply
the corresponding run on an expanded catalog.

### Version 0.6.0

0.6.0 was tagged on 19 December 2026 at `05a796d2` (tree `cb704e4e`). It writes `/6` and `/4`, the
marks of this tree, so its suite can run on this tree's catalog and nothing is fenced. `/6` has one
layout, so the proposed template is that layout, as this tree makes it. What the proof
shows is that the release's whole default suite passes on the catalog this tree makes, and
that its children read that catalog. On a template equal to the release's own layout a child's read
of either is `template`: the two cannot be told apart. So the refusal of a store at the release's
own layout that neither a child nor a parent was seen to make cannot fire for 0.6.0: such a store is
accepted whoever made it. Its catalog is the one proposed, so what the proof shows stands
(`tests/test_previous_suite_children.py`). The distinction counts again at the next revision or
mark.

What is here:

- The [published controls](e6-trials/released-0.6.0/published-controls.json), made on 19 December
  2026 by `previous_suite_evidence.py prepare` from a clone of the tag, on this Mac with Postgres
  16: on each backend a decision and a publication pass on the normal and proposed templates, and
  the engine is refused, with the layout message, on the nullable and the required column.
- The [recorded CI inventory](e6-trials/candidate-0.6.0/) from
  [run 50474841284](https://github.com/mendari-hq/mendari/actions/runs/50474841284) on the merge
  commit `de042782`, whose tree is the tag's: 28,583 tests selected, 23,086 passed and 5,497
  skipped on SQLite, 28,352 passed and 231 skipped with Postgres, and on each the same results
  digest on the ordinary stores and on layout 0. All four reports name one collection. Their
  `source_sha256` is one for each backend, because the source says whether Postgres was configured.
  The two Postgres jobs were cancelled at first and run again, whole, in the run's second attempt.
- The [signed image's two restores](e6-trials/released-0.6.0/signed-layout.json), run on 19 December
  2026 on arm64 with the published index, its signature and provenance checked first.
- The [environment](e6-trials/released-0.6.0/environment.json), whose digest is the one that run
  recorded.
- The [reviewed skips](e6-trials/released-0.6.0/skips.json), made from
  [run 50502713538](https://github.com/mendari-hq/mendari/actions/runs/50502713538) on 19 December
  2026. Its four ordinary cells ran the whole suite with no failure and ended at the missing list,
  as a first dispatch must. 5,496 tests are skipped on SQLite and 230 on the paired databases. Read
  against 0.5.2's list, what is new needs Docker, cosign, a built `verifiers/log` (its own CI job
  runs those) or the other database.

**One outcome differs from the one CI recorded, and only the tag can make it so.**
`tests/test_writer_pin.py` compares the pin of `/6` with the one the last tag holds. CI records a
release's outcomes on its pull request, before its tag exists, so the test skipped there. In the
tag's own checkout it runs and passes. Running CI's jobs again does not help: the pull request's
commit does not descend from the tag. `BEFORE_THE_TAG` in `scripts/previous_suite.py` names that
test and the words it skipped with, for 0.6.0 alone. The proof requires it to pass, puts the
recorded skip in its place, and then holds every test's every phase to CI's digest as before. The
next release that raises a mark needs its own entry.

What is not here: **the proof.** Dispatch `previous-suite.yml` with that list, and `verify` must
pass ([what one dispatch must show](#child-processes-observed-from-inside)). Record the run here.

### Version 0.5.2

The annotated tag at `78deca90` passed the checkout and inventory checks on
16 December 2026. Its own hook accepted both template definitions. Collection
on Linux and macOS selected 26,798 tests from 621 modules and deselected 668
without warnings. The Linux collection digest matched the
[six candidate reports](e6-fixture-observer.md#candidate-results-for-052).
Nine parameter names in `tests/test_failure_sides.py` differed on macOS
because the same operating system errors have different numeric values.
Both inventories named the same cases in the same order once those native
numbers were mapped to their symbols. The development tree now uses the
symbols as test IDs. The published files and raw digests are unchanged.

On 16 December 2026 the two ordinary and two expanded SQLite runs of
the tag agreed on every outcome and skip reason. Each passed 21,645
tests, skipped 5,153, deselected 668 and emitted no warnings. The driver,
two worker processes and pytest sessions exited successfully each time.
The results digest was
`478fdac8d549e66e3423180d87fd516aee59d84ae6e3a3d2f7d00aadb49731cb`.
These runs used Linux ARM64, Python 3.12.16, SQLite 3.46.1 and an isolated
network namespace. An earlier ordinary run using SQLite 3.40.1 on a
different image failed 92 tests. That failure remains part of the history.

The independent recheck counted 7,496 preparations in each expanded
SQLite run. There were 11,521 and 11,522 engine opens on the template
and 2,532 registry opens in each run. One timed retry of a busy hold
accounted for the difference. That test opened the expected engine
five times and then six times. Its outcome, cohort and observed catalog
agreed. The 76 fixture records had the same open counts.

Both SQLite runs recorded 387 child launches. There were 57 direct
reports and 330 launches without a report, including eight launches from
shared fixtures. Exactly the same 331 tests depended on those launches.
Some children run pure checks and some open their own stores. The
published reasons describe the intended use. They cannot establish which
catalog a process actually read. The [supplemental cases](#published-controls-and-supplemental-command-checks)
below remain separate.

#### The first Postgres pair failed

On the evening of 16 December 2026 (US Eastern) the ordinary pair with
direct PostgreSQL 16.16 ran on the same Linux ARM64 image with two workers.
**The pair failed, so no expanded run with Postgres was started.**

| Run | Took about | Passed | Skipped | Failed | SHA-256 of the raw report |
| --- | ---: | ---: | ---: | ---: | --- |
| 1 | 73 minutes | 26,300 | 498 | 0 | `d135b565f1825e31e740eb1d5b8fc51a5c0c1e63e60c4c9943eb3e3bdf7f72af` |
| 2 | 90 minutes | 26,299 | 498 | 1 | `13bb7dee59bcb7b039614e9c6494646fbe2fe9678bda167d78f288059c13ad1e` |

The failed test was
`tests/test_log_scheduled.py::test_the_scheduled_integration_is_bounded_in_time[postgres]`,
in its call phase on worker `gw0`. The other 26,797 tests had the same
phases and skip reasons in both runs. The report kept only the word
`failed`: at that time no local report held a failure's type or text, so
**the reason of this failure is unknown.**

What was tried afterwards, on the same image and server:

- The test alone passed 13 times, eight of them started under added CPU load.
- It passed nine times beside a script that took the log identity lock in
  another session. That lock is scoped to the schema. The script took it in the
  database's default schema and each test has a schema of its own, so it held
  another lock than the test's. **These runs never contended with the test and
  rule nothing out.** The script is kept. Its arguments, one of which would make
  it hold nothing, and its output were not.
- `tests/test_log_*.py` with two workers sharing one database ran six times.
  Five passed whole (3,082 passed, 156 skipped). The sixth took 24 minutes
  where the others took four to five, during a severe stall of the Mac, and
  failed six tests. This test was among them, with `StoreBusy` ("a transaction
  left idle past its bound, which the database ended") raised in its own setup.

The server's log shows three sessions ended for an idle transaction during
run 1, which passed, and four during run 2. A stall of the machine is the
likely cause of the original failure. **It is not proven.** The failed pair
stays in the record and no later run replaces it. The raw reports, the server's
log and the trials are in the owner's local evidence folder, not in this
repository.

### Published controls and supplemental command checks

*This section and the two after it are 0.5.2's, kept as evidence. 0.6.0's controls are
[above](#version-060).* The [published controls](e6-trials/released-0.5.2/published-controls.json)
ran a decision and a registry publication on each backend. With the proposed
indexes, both passed. With either an undeclared nullable column or an
undeclared required column, the engine refused the catalog and pytest
exited 1. The registry still passed. This exercises the shipped reader's
refusal. The [separate insert control](../../tests/test_layout_hook.py)
also tests a reader that accepts an unknown column.

Six additional cases ran in a disposable checkout of `78deca90` with
its source and dependencies unchanged. The candidate supplied the five
test files for the commands and workers in `scripts/check_layout_suite.py`,
the checker, `tests/support/bench_mounted.py` and
`tests/support/load_stalls.py`. The first ordinary trial used the tagged
stall observer and missed the injected pause in the server. Five cases
passed and the stall check failed. Adding the observer from
[#509](https://github.com/mendari-hq/mendari/pull/509) made that pause
visible. All six then passed on ordinary fixtures, [layout zero](e6-trials/released-0.5.2/commands-layout-0.json)
and [layout one](e6-trials/released-0.5.2/commands-layout-1.json).

In each layout run, the observer counted 16 preparations, 28 engine opens
and 14 registry opens. Eight of 13 launches returned their own catalog
evidence. Four commands account for the other five launches. For those
commands the parent prepared and reopened the same file, and no child
report is credited. [The evidence test](../../tests/test_previous_layout.py)
requires both reports to remain marked as subsets. These cases cannot
change the results or child counts of the original tagged suite.

### Signed image and two-store return

On 16 December 2026 the [signed release](https://github.com/mendari-hq/mendari/actions/runs/49776946310)
ran twice on Linux ARM64 in a network namespace with only loopback. The
[observations](e6-trials/released-0.5.2/signed-layout.json) include both dump
digests and the digests of the business rows. Each run used a new PostgreSQL
16.16 server. Cosign 3.1.6 verified the index, release workflow identity,
tag and build provenance. Every open used a fresh process in that image.

| Point of observation | Engine layout | Engine events | Registry events |
| --- | ---: | ---: | ---: |
| Before expansion | 0 | 3 | 1 |
| After new work on both stores | 1 | 6 | 2 |
| After removal and new work | 0 | 9 | 3 |

Both stopped dumps, one from each layout, restored into separate empty
databases. Both reopened with the original rows and chains. Disconnecting
after dropping the first index left the entire expansion in place. The
complete reversal changed only the two indexes and the layout marker. Both
histories retained their exact prefixes through all three writes.

The rehearsal (`tests/test_upgrade_rehearsal.py`, as it stood at the tag `v0.5.2`) used no
host port or mount. It was run with Docker, Cosign and the locked dependencies by

```sh
MENDARI_SITE_E2E=1 MENDARI_REHEARSAL_REPORT="$evidence/signed.jsonl" \
  uv run --frozen pytest -n0 -p no:cacheprovider tests/test_upgrade_rehearsal.py \
  -k signed_reader_extends_and_restores
```

The wheel also wrote and verified both histories across expansion and return
on SQLite, PostgreSQL 16.16 and PostgreSQL 18.7. The latest-release job ran
locally on both Postgres versions with transaction pooling. Each had 72
passes and ten skips for a writer-mark crossing. The first 18.7 attempt
used a 16.x dump client and failed its two Postgres backup cases. Both those
cases and the full rerun passed with 18.7 dump and restore clients.

The signed image kept engine `/5` and registry `/4`. This is a layout change
within one writer generation. The migration across writer marks is the next
section's. The synthetic registry
had no external signing history. This exercise cannot establish off-machine
recovery time, loss limits or permission to restore a live registry.

### The signed release across the mark

The engine's mark rose to `/6` after 0.5.2, so `tests/test_previous_layout.py` asks for a
second proof of that release,
[`signed-crossing.json`](e6-trials/released-0.5.2/signed-crossing.json). The
published 0.5.2 image writes both stores, at each of its two layouts. With an
engine of it still open, a local build of this tree migrates them. The open
engine's next write is refused by the database, a new one is refused at open,
and a restore of the dump made before serves 0.5.2 again with its exact rows
and chains. This wrote the proof, from a clean checkout, with Docker, Cosign
and the locked dependencies. It is skipped here, where the pinned release is at this tree's
marks: make it again from the tag `v0.6.0`.

```sh
MENDARI_SITE_E2E=1 MENDARI_SIGNED_CROSSING=write uv run pytest -n0 -p no:cacheprovider \
  tests/test_upgrade_rehearsal.py -k signed_release_across_the_mark
```

It is bound to both pairs of marks and to the digest of each file that
migrates, recognises or fences a store (`SOURCES` in
`tests/support/signed_crossing.py`): the marks, migrations and catalogs, the
engine's hook and flag, the mark each chained row names, and `cli.py`, whose
`mendari migrate` was run. `tests/test_previous_layout.py` reads the code for
those names and fails on a file that is neither bound nor listed as apart with
a reason. Change a bound file and the release needs the proof made again. It names the commit it was made at for information only: the squash
merge and the version change make another. The candidate in it is signed by
nobody, and it says so. Both images signed are rehearsed after publication, from the tag
`v0.6.0` (`MENDARI_REHEARSAL_DIGEST`, the engine plan's step 10).

Where Cosign is not installed, Sigstore's own image of it can stand in through
a `cosign` on the path that runs `docker run --rm -i` on it, by digest.

## The proof on GitHub

[previous-suite.yml](../../.github/workflows/previous-suite.yml) runs the release's
default suite, without its browser, slow and older tests, on GitHub's Ubuntu
runners. The paired sessions have the direct server, PgBouncer and the lock check,
as the CI jobs that recorded the same tree did. It has passed once, on 0.5.2
([the passing run](#the-passing-run)), and has not run on 0.6.0. Only a person starts it, from the Actions page or with `gh workflow run previous-suite.yml`,
once the file is on `main`. It takes no input and changes nothing.

| Job | What it does | Cut at |
| --- | --- | ---: |
| `prepare` | Makes the normal, proposed, nullable and required templates for SQLite alone and with Postgres. The tag must pass a decision and a publication on the first two and refuse the engine on the other two, with the exact layout message, on each backend. | 40 min |
| `ordinary` | Four jobs: SQLite and the paired databases, each twice, on the tag's own stores. | 170 min |
| `expanded` | The same four on the proposed layout. It starts only after every ordinary job passed. | 170 min |
| `verify` | Checks every seal, compares the four pairs, then runs `check_previous_layout.py` over all the raw reports. | 45 min |

One session took 51 to 74 minutes with Postgres on these runners
([run 49747331351](https://github.com/mendari-hq/mendari/actions/runs/49747331351))
and GitHub cuts a job at six hours. So each session has a job of its own, ended
at 140 minutes. The SQLite sessions run again there because the independent
check compares both databases' evidence from one kind of machine.

**A pair split over two jobs is compared as strictly as one capture.**
[previous_suite_evidence.py](../../scripts/previous_suite_evidence.py) requires
two equal inventories, then calls the collector's own comparison and its check
against the ordinary pair. The eight machines must also agree on the Python build,
SQLite, architecture, system, `pg_dump`, git, uv and Node. A run whose jobs
land on runner images that differ in one of these fails the proof. The image's version is
reported and may differ. On the SQLite evidence of 16 December, split in two,
this produced the two saved summaries exactly, and it refused the failed
Postgres pair.

**Every compared program that can be pinned comes from a pin, not the image.**
[Run 50126359530](https://github.com/mendari-hq/mendari/actions/runs/50126359530)
on `main` 78f60fb3 passed all eight cells, and `verify` refused it: "the runs were
made on different machines: node". GitHub rolls a new runner image out gradually,
over days, and while it does the jobs of one run land on either image at random:
six cells ran on image 20261129.15.1 with Node v24.22.3, and `prepare` and
`sqlite-expanded-1` on 20261214.36.1 with Node v24.24.0. The workflow took Node
from the image. Pinning the label does not stop that mix; taking each compared
program from a pin makes it harmless. So every job that seals a machine record
(`prepare`, `ordinary` and `expanded`; `verify` seals none) now takes:

| Compared | From |
| --- | --- |
| system, architecture | the runner label `ubuntu-26.04`, not `ubuntu-latest` (every job) |
| python, build, sqlite | uv's own build of `RELEASED_PYTHON` for the pinned uv (`UV_PYTHON_PREFERENCE: only-managed`: never an interpreter the image puts on the path); its SQLite is built in |
| uv | `setup-uv` at `version: "0.13.6"` |
| node | `actions/setup-node`, at the SHA `ci.yml` uses, with `NODE_VERSION` `24.24.0`, without a cache |
| pg_dump | `postgresql-client-16` at `PG_CLIENT_16`, `16.16-1.pgdg26.04+1`: the image's own only at that build, otherwise installed from apt.postgresql.org, or from its archive (which keeps every build after the pool drops it) only when the pool no longer has it. The step fails on any other build |
| git | **the image, by choice.** GitHub's images take git from the git-core PPA, which keeps only its latest build. Ubuntu's own release-pocket build of git stays in the archive for the life of 26.04 and could be pinned with `--allow-downgrades`, but that would run older than the git CI's recorded inventory and the git `actions/checkout` is tested against, so the image's stays |

The machine record also names the image (`image_os`, `image_version`, GitHub's
`ImageOS` and `ImageVersion`). A refusal names the images the eight runs were on, as
"the runs were made on different machines: git. The runs landed on more than one
runner image (GitHub rolls a new one out over days): <ImageOS> 20261129.15.1,
<ImageOS> 20261214.36.1." when they differ, and the one image when they do not.
git's version still has to agree in all eight cells. A run whose jobs land on two
images with different git fails the proof and says so: start a new run. The comparison is as strict
as before.

Every job, a failed one too, seals its files with their SHA-256 and hands the
seal's digest to `verify` as a job output, outside the artifact. Evidence names
the run, the attempt, the commit and the earlier attempts and dispatches.
Nothing is started again automatically but a test a rule below names (none for 0.6.0), and
one attempt cannot use another's evidence. After "Re-run failed jobs" the proof fails by design. Use "Re-run all
jobs" or a new run, and record what failed here. The artifacts are kept for 90
days and anyone signed in to GitHub can download them from a public repository.
They hold synthetic test data only, the redacted failure texts, the server's
settings and its log lines without statements.

### The passing run

[Run 50170957509](https://github.com/mendari-hq/mendari/actions/runs/50170957509), the
workflow's fifth dispatch, on `main` 08d28243 (the first commit after #533, 3dc3adb7, which
pinned every compared program),
attempt 1, from 22:16 to 00:13 UTC on 17 and 18 December: `prepare`, all eight cells and
`verify` passed. Its jobs again landed on two runner images, 20261129.15.1 and 20261214.36.1,
and this time every compared program agreed, the pins doing what they were added for: Python
3.12.16 (uv's build), SQLite 3.53.1, uv 0.13.6, Node v24.24.0, `pg_dump` 16.16
(`16.16-1.pgdg26.04+1`), git 2.56.1, x86_64, Ubuntu 26.04.

| Backend | Selected | Passed | Skipped | Deselected | Runs again |
| --- | ---: | ---: | ---: | ---: | --- |
| SQLite | 26,798 | 21,644 | 5,154 | 668 | none |
| Paired (direct and pooled Postgres) | 26,798 | 26,640 | 158 | 668 | one, in `paired-expanded-1` |

The figures are each repetition's: both repetitions of each backend, ordinary and expanded,
agreed, as `verify` requires. The one run again was the stall watch's test, by its rule below,
and it passed at its first attempt; the read back past the drain did not fail. `verify` bound the
proof to the tag (`v0.5.2`, commit 78deca90, writers `mendari-engine/5` and `mendari-registry/4`)
and to the template's digest. The sealed reports are kept for 90 days as the run's
artifacts; a copy is outside the repository (`var/qualification/foundation-20261216/previous-052/`).

What it shows: the published release's whole default suite passes on the `/5` revision 1
template, the `/5` catalog at writer `mendari-engine/5` with the two partial queue indexes
(`decisions_pending_org`, `decisions_pending_org_agent`) that `/6` batch 0 kept for its revision
0, as on its own stores. `check_previous_layout.py` rebuilt every in-process open and catalog
independently of the tag's hook and accepted them. The registry stores stayed at their own
layout.

What it does not show:

- **What each child process without a report of its own opened.** Each paired repetition
  launched 478 child processes, of which 57 reported; each SQLite one 396, of which 57. The
  other 421 and 339 are accepted by their declared reasons alone, and some of those reasons say
  the child opens the store the test opened first, the template (a worker that exits during a
  request, another process holding a lock, a command or a crashing writer, another Python
  process writing to the same file). A declared reason cannot establish what the child read.
  The observation that closes this passed on 0.6.0
  ([Child processes, observed from inside](#child-processes-observed-from-inside)).
- **Any `/6` store.** `/6` raised the engine's mark, so 0.5.2 is fenced from it, and its suite
  cannot pass there: the fence scenarios held it (`tests/test_older_releases.py`, as it ran at the
  tag `v0.6.0`), not this proof. A further `/5` revision would need the hook
  and this workflow extended first (both know revisions 0 and 1 alone).
- The 668 browser, slow and older tests, and the 158 skips listed below.

### The last dispatch on 0.5.2

[Run 50446952621](https://github.com/mendari-hq/mendari/actions/runs/50446952621), attempt 1, on
19 December 2026 from `main` 864b3554, **did not pass.** `prepare`, the four ordinary cells and
three of the four expanded cells succeeded. `paired-expanded-2` failed, so `verify` refused
without comparing anything. The cell had two failures, both of 0.5.2's own tests:

- `tests/test_no_wait_under_lock.py::test_a_write_stopped_after_its_commit_left_holds_nothing_under_the_lock[hub_archives]`:
  the row was read before the server had committed it.
- `tests/test_load_stalls.py::test_each_processs_stalls_reach_the_driver_and_each_answer_says_when_it_was_seen`:
  the watch missed a pause that fell between two of its ticks.

A rule could have run the second again alone, but two failures fail a cell whatever the rules
say. Both tests are repaired in 0.6.0. The proof moved to 0.6.0 with the pin, and 0.5.2's is not
run again. The three expanded cells that succeeded had each accepted every launch of their
children (`check_children`); without `verify` that is no proof.

### The first dispatch on 0.6.0 (19 December 2026)

Run 50514837290 did not pass. Its four ordinary cells did. Of the four expanded ones,
`paired-expanded-1` never started (bpftrace ended before it began: see "Two kinds of runner"), and the three others failed with the same 14 tests: 13 of
`tests/test_previous_suite_children.py` and
`tests/test_previous_suite.py::test_pytest_reports_survive_the_worker_handoff_without_a_second_process`.

**Cause.** 0.6.0 is the first release whose suite holds the tests of this tool. The installed
recorder and the one those tests load had one module name, `_previous_suite_child`. The tests'
line does nothing where that name is loaded, so their recorder never started; and the release's
copy of the observer, imported by a test, found the installed recorder by that name.

**Behind it**, hidden by the failed tests, from the saved reports with those 14 taken as passed (in a
copy, for diagnosis alone). The results, skips, layouts and cohorts are as recorded, in each of the
three cells. `check_children` refused 23 launches of the same two files, in each cell. The same name
was the cause of all: a pytest that a test starts under the release's own observer declared the
installed recorder's process one of the collector's (31 processes with no ledger), and in an
environment a test makes, the test's recorder loads first and kept the installed one out. Then two
faults of the last job, apart from the name:

- The run's report on the paired databases was 134,883,631 bytes, indented, and the last job reads
  134,217,728 at most. It is written on one line now (about 81.6 MB); the limit is unchanged.
- `gather` did not copy what the exec observer printed into the pair's folder, where the independent
  check reads it, so that check refused every expanded run. It is copied now.

**Fix.** A recorder's module name is made from its session's folder of reports. The observer finds
its recorder by the file beside its own copy, never by a name, so one a test imports finds none. Two
recorders now share a process, in either order, 0.6.0's published one included: each wrapper carries
the marks of those beneath it, the finder does not answer one it is asking, and a fork begins at its
first event, whichever recorder's fork hook runs first.

**Shown**, on macOS and in a Linux container (arm64, Python 3.12.16, bpftrace 0.27.1), one file a
session, serially, on the proposed template: with the tool as it was, the 14 fail and the same
launches are refused; with the fix, no test of 0.6.0's two files fails and `check_children` accepts
every launch. On SQLite on both systems, and on the paired databases on macOS alone. Apart from
bytecode that only a first run writes, the installed recorder recorded everything it had, and 30
processes more in one file and 31 in the other, which had reported nothing. This tree's copies of the
two files pass under its own recorder too, as the next release's will run.
`test_two_recorders_in_one_process_each_record_the_whole` holds each order, with this tree's
recorder and 0.6.0's. With every refusal above repaired in the copy, `gather` and the independent
check pass; there `paired-expanded-2` stood for the half that never ran, and six launches for the
reports they now make.

**After review.** A fork made during an import, the observer's own `session()` call and a process
whose test replaces `os.getpid` each have a test that fails without what they need; the recorder
keeps the true `os.getpid` from its start. Under `coverage run`, a program's own connection is now
its own: the calling code alone is asked whether it is coverage's, not every frame below it.

**Still to be proven** by a new run: the whole suite, with four workers, on the runner's x86_64
kernel; the first half of the paired expanded pair; and `verify` on evidence nobody amended.

### Two kinds of runner (19 December 2026)

Run 50547587517, on the branch that mended the recorder, lost `sqlite-expanded-1` and
`paired-expanded-1` before any test: bpftrace ended five times out of five with "open dir error".
The cause is the machine. GitHub serves one image, `ubuntu-26.04`, on machines with an Azure
kernel and on others with an AWS one (`7.0.0-1024-azure`, `7.0.0-1021-aws`). bpftrace's file is an
archive that mounts itself through FUSE to run. On ten Azure machines and two AWS ones (run 50554242456) it ran 10
times out of 10 on each Azure one and never on an AWS one; unpacked first, it ran 10 times out of
10 on both. `paired-expanded-1` of run 50514837290 had been given an AWS machine too. The second
launch added in a75c0f92, for what was taken for a race, could not help and is gone: root unpacks
the checked file once, and one start is enough. The kernel is sealed with each cell's evidence and
is not one of the things two cells must share.

### The passing run on 0.6.0

[Run 50558915792](https://github.com/mendari-hq/mendari/actions/runs/50558915792), attempt 1, from 00:22 to 03:04
UTC on 20 December 2026, on `main` `4be83103`: `prepare`, all eight cells and `verify` passed.
`verify` bound the proof to the tag (`v0.6.0`, commit `05a796d2`, writers `mendari-engine/6` and
`mendari-registry/4`) and to the template's digest
(`f0bdc3de21fadcd0dbff5eba55754fc8cfdedcd43d56e6b83d424f5f0cb8ebeb`).

| Backend | Selected | Passed | Skipped | Deselected | Runs again | Launches, each repetition |
| --- | ---: | ---: | ---: | ---: | --- | ---: |
| SQLite | 28,583 | 23,087 | 5,496 | 670 | none | 426 |
| Paired (direct and pooled Postgres) | 28,583 | 28,353 | 230 | 670 | none | 529 |

The figures are each repetition's, and both repetitions of each backend agreed, ordinary and
expanded. One test more passes and one fewer is skipped than CI recorded, as `BEFORE_THE_TAG`
says. Every launch was accepted by what its processes reported or executed, but for the two with
`-I -S`, accepted by their command line. None was accepted by a declared reason:

| What the launch did | SQLite | Paired |
| --- | ---: | ---: |
| Read the template's catalog (`template`) | 122 | 162 |
| Read only stores a child of its own test made (`own`) | 4 | 13 |
| Read a catalog, in a test the tag names for making its own (`own-catalog`) | 28 | 41 |
| Read no catalog, and connected to a database outside a store (`connected`) | 41 | 41 |
| Read no catalog and made no such connection (`nothing`) | 223 | 264 |
| Started no Python, by the kernel's record (`no-python`) | 6 | 6 |
| Started a Python with `-I -S` (`site-less`) | 2 | 2 |

The two paired ordinary cells ran on AWS machines and the six others on Azure ones. So the
unpacked bpftrace's starts on AWS are shown by its own trial ("Two kinds of runner"), not by this
run. The sealed reports are the run's artifacts, kept for 90 days.

What it does not show: a catalog other than the one 0.6.0 makes itself, so who made a store at that
layout is not checked ([Version 0.6.0](#version-060)); and the 670 browser, slow and older tests
and the [reviewed skips](e6-trials/released-0.6.0/skips.json).

### Child processes, observed from inside

Built after the passing run, in `tests/support/previous_suite_child.py`, the observer's
`Ledger` (`tests/support/previous_suite.py`) and `check_children` in
[previous_suite.py](../../scripts/previous_suite.py). It runs only on a template (the expanded
cells and their reruns). On GitHub it ran on 0.5.2 in dispatches that did not pass, and then passed
on 0.6.0 ([the passing run on 0.6.0](#the-passing-run-on-060)).

- **From inside each child.** For one session the collector adds a `.pth` file to the tag's own
  `.venv` site-packages, and removes it after (a second one in the same environment is refused).
  Its one line loads the recorder from the session's scratch folder. Every Python of that
  environment loads it before running anything of its own, whatever environment the test gave
  it (`env={}` and `-I` included), and a fork of an observed process, or of a pytest worker, is
  observed too. The recorder writes one file of JSON lines per process, a line at a time as it
  happens, so a process killed part way keeps what it recorded: the process and its ancestors
  (pid and start time from `/proc` on Linux), each store it opened (backend, store, a file's path
  or a Postgres URL without user, password or any key that names a secret), each catalog its
  store code checked (`_checked_layout`: the stores present, object count, catalog digest,
  triggers and marks, in the form the tag's hook reports), whether an open raised or migrated,
  each committed write (`mendari.core.db._wrote`), and each connection to a database made by any
  code, SQLite's (its own `sqlite3.connect` audit event) and psycopg's (`psycopg.connect`,
  `Connection.connect`), by where it went. At startup it imports only `time`, so a fresh
  interpreter's modules are otherwise unchanged; it wraps the store modules and psycopg only when
  the child imports them. The line loads it once a process, though `site` may read the same
  site-packages twice.
- **The launches.** The tag's hook counts each launch on a test or a shared fixture. On a
  template, each pytest process of the collector keeps a ledger beside it: its audit hook, added
  after the hook's, reads the hook's own count on the same event, and around a multiprocessing
  start, and records the owner, the instant, the process the launch started (its pid and, on
  Linux, its start time, read when `subprocess.Popen`, `os.posix_spawn`, `os.fork` or the
  multiprocessing start returns) and, for a Python command line, the options it gave the
  interpreter. A count it did not see rise as it happened is refused.
- **The matching.** By pid, never by order: a launch's process is the one the ledger says it
  started, or, where that one reports nothing (a shell, `uv run`), each nearest observed process
  below it. Everything observed below those, a grandchild, a fork, is that launch's. A process a
  pytest process starts for itself, with no launch (multiprocessing's resource tracker, a
  forkserver), is spare; a spare that opened a store or connected to a database fails the run.
- **What `verify` accepts.** A launch is accepted by what its processes read: the template (the
  parent's prepared store, or a peer on it), or the release's own layout in a store a child of
  the same test made itself, or in one a parent of the reading process made for it (`parent`,
  below), or nothing at all (a child that opens no store and connects to no database, shown by
  its report). An in-memory database is only ever the process's own that reads it. A child that read no catalog but connected to a database
  outside a store's backend (the release's CLI probes a target with SQLite's or psycopg's own
  connection) is `connected`, and `connected` counts every launch with such a connection. A
  launch the ledger shows started a Python with `-I -S` (the tag's
  `test_the_local_candidate_is_a_separate_producer`), which reads no site-packages and so can
  neither load the recorder nor import the release unless its own code adds them, is accepted by
  those options, as `site-less`. It fails any other launch with no report, whatever its reason;
  a read of any other catalog, unless the test is in a cohort the tag names for making its own
  catalogs; a store at the release's own layout that no child of the test made; a process that
  opened a store or connected to a database and is no launch's; a lost record; and ledgers that count other launches than the hook. The declared
  reasons stay as a cross-check: each reason's launches are listed by what they were observed
  to read (`by_reason`).

- **A store a parent made for its child (`parent`).** The tag's benchmarks make a store in one
  child and hand a copy of it to a later one: `bench_data`'s and `bench_mounted`'s targets copy
  the seed file byte for byte (`path.open("xb")`), `test_bench_data_grid` makes a database with
  `CREATE DATABASE ... TEMPLATE` the seed, and the e6 fixture's prepared run copies its own
  template with SQLite's backup into a file it connects to first. The copy is at the release's
  own layout and no child made it, so it is accepted only by what its maker was seen to do. The
  tag's hook does not show it: it counts the opens of the test's own process by catalog, with no
  path, and the copy is no open; the recorder records nothing for a pytest process of the
  collector. So the record is new, on both sides. The ledger keeps, by owner and instant, once
  that owner has launched a child, each file the pytest process creates or empties (Python's
  `open` audit event, raised before the open, with `O_TRUNC`, or with `O_CREAT` of a file not
  there yet: an append or a lock on a file already there makes nothing; or a SQLite connection
  to a file not there yet), each file it reads (an `open` that may read and empties nothing, of
  a regular file that is no code and outside the interpreter's own folders, or a SQLite
  connection to a file already there; nothing is opened to tell), and each database it makes
  (psycopg's `Cursor.execute`, wrapped once psycopg is imported, its statement read for
  `CREATE DATABASE` and the template it copies). Each child's report holds the same for its own
  process (`created` and `file_read`, written by hand as the start line is, since an import's
  own cached bytecode is a creation too), and each open's start and end instants. A read of the
  release's own layout in a store no child of the test made is accepted only when the store is
  one the launch's pytest process made during the same owner before the launch, or one a
  process of the launch above the reader made before the reader began, or one the reader made
  itself before the open that read it began; and only where that maker also read, by the same
  instant, a store a child of the same owner had made by then (the open that made it had
  ended), or, for a database, copied a template a child had made before the copy. A database
  made with no `TEMPLATE` copies `template1`, which no child makes, and is refused. The tag's
  copy creates its target (`path.open("xb")`) before it reads the seed, so the read need not
  come before the creation, only before the reader. A file is matched by its real path, a
  database by its host and name, whatever port reached it (the tag's grid reads the copy through
  PgBouncer and proxies of its own). It shows who made the store, when, what the maker read of
  the owner's children's stores, and from which template a database was copied; it does not
  follow a file's bytes from the seed to the copy.
- **Each launch names its program.** The ledger keeps the program a launch ran, as the
  launch's own PATH and folder find it (by the name it was run by, a link not followed), and a
  launch with no report is refused naming it.

The tests use stand-in children: real interpreters loading the recorder by the collector's own
line, opening this tree's stores. One builds a real environment with the line in its `.pth`
file and runs the observer's own ledger over a stand-in of the tag's hook
(`tests/test_previous_suite_children.py`), with a multiprocessing spawn, whose resource
tracker starts first and takes no launch. A Python behind a shell is matched through the
shell's pid, its parent. A stand-in of the tag's benchmark copies in a real environment, with
the observer's own ledger: a store a child made, copied by the session and read by a later
child of the same test, is `parent`; the same copy read during another test, a copy made before
the test's first launch, a store made outside the session and the copy without the session's
read of the seed are refused. Synthetic runs refuse a copy whose maker read no store a child of
the test made, or read it before the child had made it or after the reader began, a reader's
own copy made after its read, a database copied before its template was made, and one made
with no `TEMPLATE`; and an append or a lock on a file already there is no creation. A launched Python's
own copy for its child, a database made on the test server with `TEMPLATE` and read through
another port, an in-memory database, and another environment's Python with and without the
collector's line in its site-packages are covered too.

**What one dispatch must show.** Once 0.6.0's [missing files](#version-060) are on `main`, start
the workflow from the Actions page or with

```sh
gh workflow run previous-suite.yml --ref main
```

and `verify` must pass. In `verified.json`, `cases.paired.observations` and
`cases.sqlite.observations` each hold `children` for the two expanded repetitions:
`launches` (478 and 396 on 0.5.2; 0.6.0's are not known yet), every launch in `classes` as
`template`, `own`, `parent`, `nothing`, `connected`, `site-less`, `own-catalog` or `no-python`,
no `missing` or `other`, and `spare` only processes that opened nothing. On 0.5.2 `no-python` was
to be the six shells on each backend below. Any other on 0.6.0 is a launch that reported nothing
and ran no Python, and is read before the row closes. `verify` prints the same to the run's summary. A refusal names
the owner and what was not shown. Record the run here, as for the passing run, before
closing the first half of statement 8's open column.

**The first dispatch**, on 0.5.2. [Run 50251697094](https://github.com/mendari-hq/mendari/actions/runs/50251697094),
attempt 1, on 18 December: `prepare` and the four ordinary cells passed; each of the four
expanded cells refused with the same text, and so did `verify`. Every other launch was accepted
by its report. Two kinds were refused:

- **A copy at the release's own layout** (SQLite: 11 launches of five owners; paired: one more,
  `test_bench_data_grid.py::test_every_cell_runs_and_reconciles_on_postgres`). The fixtures
  `test_bench_data.py::report[0]`, `test_bench_mounted.py::report` and
  `test_e6_fixture_inventory.py::pair`, and the tests
  `test_bench_mounted.py::test_only_disposable_copies_escape_and_a_failed_consumer_is_cleaned`
  and `test_refuse_bad_copies_before_use_and_reclaim_each_failed_worker`. In each a child made
  the seed (its report shows the open find nothing and make it), and another read a copy of it:
  made by the test's own pytest process (the two tests, and the grid's `CREATE DATABASE`), by
  the launched script above the reader (the two `report` fixtures), or by the reader itself,
  with SQLite's backup, and in memory (the e6 fixture's prepared run). The run held no record of
  who made a copy, so none could be accepted. `parent` above is what closes it, and that
  dispatch's evidence cannot show it: it was made before the record.
- **Six launches with no report on each backend**: one of
  `test_ci_action.py::test_what_cannot_be_checked_fails_and_says_why`, three of
  `test_deploy.py::test_the_documented_copy_off_the_machine_installs_nothing_it_has_not_checked`
  and two of `...never_takes_a_rewritten_head`. None started another interpreter. Each is a shell
  that the tag's hook counts because its text names a Python, and that on that run reached
  none: the action's `check` step (`bash`) runs `"$MENDARI"` only for an agent folder that
  exists, and this use names none; the guide's nightly copy (`sh -c`) runs `python3` only when
  the copy already holds `log-keys.json` and nothing was refused before, and its `mendari` is
  the test's shell stand-in. The launches of the same tests that did reach `python3` reported,
  from the tag's own environment, so a line in another interpreter would change nothing. No
  report can show that a shell ran no Python: that needs every program the shell executed,
  observed. The kernel's audit of `execve` for the runner's user (auditd, root on the runner)
  would give each one's executable path, with a count of records lost; this is not built, and
  the launches stay refused, each named with the program it ran.

So a later dispatch had to show every launch of the first kind as `parent` (or `own` or
`template`), and the six of the second as `no-python` by the exec record below, with no launch
refused. None that did passed `verify`.

### What a launch with no report executed

A launch of which no process reported is accepted only by what the kernel saw every process
under it execute (`scripts/previous_suite_execs.py`). The expanded jobs fetch bpftrace's own
static x86_64 build, `v0.27.1` by its SHA-256 (`BPFTRACE_VERSION`, `BPFTRACE_SHA256`; never a
package of the runner image), check it and its version, and give it to the collector
(`--execs`). For each session on a template, `previous_suite.py` starts it with `sudo -n` before
the session and stops it after (SIGINT, which sudo hands on; its `END` then prints its counts),
and the run's report keeps the record as `execs`; bpftrace's output and what it said are kept
beside the report (`run-N.execs.txt.gz`, `run-N.execs.err`, sealed with it), and reading a run
derives its record from that output again, refusing one that differs or whose output is missing
(`kept`). bpftrace prints a line for each new process
(`wake_up_new_task`, a thread is none) with the process that made it, for each execution
(`sched_process_exec`) with the executable the kernel mapped and the path asked for, and for
each process's end, each process by its pid and its start time in nanoseconds of boot time,
which is `/proc`'s start time in clock ticks (100 a second) times ten million; and at its end how
many of each it counted in the kernel. Its `begin` comes before its probes are attached (its
own documentation), so `start` returns only once a fork, an exec and an exit were printed,
running a marker (`/bin/true`) until they are, and the record is watched from the latest of the
first instants of each kind (`watching`); a record with no such instant is not whole. The record keeps the processes the collector's own process
made and those they made, at any depth, by who made each (a process handed to another parent
when its own ended stays its maker's).

The rule, which errs to refusal: a launch with no report is `no-python` only when the record
is whole (it begins, it ends, it holds as many lines of each kind as the kernel counted, and
every line reads), was watched from before the launch, and holds the launch's process once, by the
ledger's pid and start tick, having executed something; and when no process under it, at any
depth, executed a Python, and each ended before the record did. An execution is a Python when
the kernel's executable or the path asked for is named `python*` or `pypy*` (the executable of
a `#!` script is its interpreter, and a link is resolved: `.venv/bin/pytest` maps
`python3.12`), when the path is in a `.venv`, or when either name is empty or cut at the
record's length. Refused too, as what could have run a Python the record does not name: the
dynamic loader (`ld-*`, `ld.so`: `ld-linux-x86-64.so.2 /usr/bin/python3` maps the Python
without executing it), a program from no named file (a memfd, a descriptor executed), and a
client that has a process the launch did not make start a program (`DELEGATES`: `docker`,
`podman`, `nerdctl`, `ctr`, `crictl`, `kubectl`, `systemd-run`, `systemctl`, `machinectl`,
`ssh`, `at`, `batch`). Anything else refuses the launch, saying why. Three limits are stated,
not closed: what a program that is no Python reads (a `sqlite3` or `psql`) is not observed; a
Python under another name (a hard link or a copy) or a program that embeds one is not
recognised by its name; and a process outside what the launch made that acts for it otherwise
than through a client named there (a daemon it writes to, a helper the kernel starts) is not
seen.

Stand-in records (`tests/test_previous_suite_children.py`): a shell whose children ran no
Python is accepted; one whose grandchild ran `python3`, a `#!` script, a `.venv` entry point,
`pypy3`, an unnamed or a cut executable, the loader, a memfd or a descriptor, `docker`,
`podman`, `systemd-run` or `ssh` is refused; so are a run with no record, a record cut
short, one that lost events, a torn or unreadable line, a launch not in the record or that
executed nothing, a record that began after it or whose probes are first seen after it, one that never shows
every probe attached, a process under it that outlived the record, and
a ledger with no start time; a pid used again is told apart by its start time, and two processes
of one pid in one tick refuse. The observer was run for real in a disposable privileged
container (Docker Desktop's linuxkit 6.12.76 kernel, arm64, bpftrace 0.27.1's aarch64 build),
started and stopped by the module's own `start` and `stop` (root in the container, so `sudo -n`
was a stand-in there): the marker, then `bash -c 'sh -c /bin/true'` then `bash -c "sh -c 'python3 -c pass'"`, and the same shell again
with the observer killed. Its output, and the script that made it, are kept in
[e6-trials/exec-observer](e6-trials/exec-observer/),
and the reader decides it as it must: the first launch `no-python`, the second refused (`python3.12
ran under it (/usr/local/bin/python3)`: `sh` was `dash`, the kernel's names), the killed record
refused as cut short; the record is watched from the marker's exit, 127 ms after `begin` and
before the first launch, and `kept` derives it again from the compressed output. An earlier run
in the same container ran the observer as a user through `sudo -n` with `use_pty`, as the
runner does, and the SIGINT reached bpftrace through sudo. The runner's own kernel and the
x86_64 build are first exercised by the next dispatch.

### Every skip is reviewed

Runs that agree with each other can all skip the same test for want of a program
or a server. So each session, and `verify` again, is held to the
reviewed list of the pinned release ([0.5.2's](e6-trials/released-0.5.2/skips.json), and 0.6.0's
once [it is made](#version-060)): for each backend every skip
reason, how many tests it covers and the digest of their ids, with the ids
themselves for the paired run. A test more, fewer or skipped for another reason
fails and is named. The digest of every test's phases must then equal the
recorded CI report's ([0.6.0's](e6-trials/candidate-0.6.0/)). `verify` also refuses a
machine without `pg_dump`, git, uv or Node, even if all eight lack it.

0.5.2's list was rebuilt from the local raw reports of 16 December and checked
against CI's digests, because CI kept no test ids. These differences gave exactly
the recorded SQLite digest `71ec2ae1` and paired digest `c3184cab`:

- rsync and Docker are on the runner, so four tests run that the local image skipped.
- `verifiers/log` was built locally and is not built in CI. Ten paired tests
  (five on SQLite alone) pass their Python part there, then skip before the
  TypeScript verifier reads the result. This workflow does not build it either.
- With PgBouncer, 346 of the 347 tests that the local paired run skipped for
  want of it run and pass. The other one, the pooled case of a crash while
  signing without a key, skips because nothing is signed without a key.

That leaves 158 paired skips, none for want of a server or a pooler. Most are
the SQLite half of a Postgres test, or the reverse. These are not, and this
proof does not run them: the five that start the one-machine install or need
Cosign, the three that need HL7's cached packages, the last part of the ten
above, the two that need LangGraph, the five that need a file system that
ignores case and the three that need PostgreSQL 18.

### No test of 0.6.0 is run again

`RERUNS` in [previous_suite.py](../../scripts/previous_suite.py) is empty. It held a rule for each
of three of 0.5.2's own tests, described below, and 0.6.0 repaired all three. The mechanism
stays, held by synthetic rules (`tests/test_previous_suite.py`), and a rule names the one release
it is for. A race found in 0.6.0's own suite gets a rule only after the same review: its cause, its
repair on `main`, and a signature narrow enough to refuse any other failure. Otherwise one
failure fails the cell.

#### The rules 0.5.2 had

0.5.2's own `tests/test_load_stalls.py::test_each_processs_stalls_reach_the_driver_and_each_answer_says_when_it_was_seen`
failed twice in CI (runs 49977847984 and 50004311106), each time on SQLite at its
line 344 with an empty late list, `('server', [], 80)`. Its stall watch sets the
next tick's deadline after taking its samples, so a stop in that gap goes unseen.
`main` fixed the test in #509 (3619ad69); the tag cannot change. The test is in the
tag's subprocess cohort: it makes a store of its own, so it never reads the layout
under proof.

0.5.2's own `tests/test_read_back_after_the_drain.py::test_reads_back_past_the_drain_answer_as_while_serving[postgres]`
failed once in the proof's run 50068400391, in `paired-expanded-1` alone (seven of
eight cells passed), at its line 89: `Counter({'answered': 151,
'StoreBusy(connection)': 7, 'StoreBusy(statement)': 2})`, where the test asks for
`{'answered': 160}`. A read back past the drain is given two seconds for its first
try (ADR-0029), so a Postgres that stalls longer refuses it, rightly; pausing a
disposable server 2.6 s reproduces it. `main` fixed the test in d21e9ce5, which
fails a refusal only when it comes before those two seconds. This test reads the
template's store, but by id: the layout under proof adds only two queue indexes,
which such a read does not use.

0.5.2's own `tests/test_job_steps.py::test_callers_at_once_and_a_busy_store_still_leave_one_report_a_job[sqlite]`
failed once, in run 50438698989, in `paired-ordinary-2` alone, on the stores 0.5.2
makes itself. Its busy store, which the test simulates in Python, refuses every
sixth session. When it refuses a slice's read and then the release of that slice's
claim, nothing says whether the slice paid, so once the claim runs out the job
waits for a person to confirm (`JobPaused`), rightly. 0.5.2's test expects it to
end unaided. `main` fixed the test in 839477cc, which confirms and holds that
order of refusals in a test of its own. The rule takes that pause alone, raised at
`src/mendari/evals/store_jobs.py:830`, on either database. The kept text does not
reach back to the test's own line, so the same pause in the test's first job, on a
free store, would read alike; that job meets no refusal, and would pause again in
every attempt.

So `RERUNS`, beside the reviewed skips, named each test, the release it is for, the reason and its
signature, the end of pytest's text of a failed call, and the type it raised (an
`AssertionError`, but for the paused job's):
for the stall watch `('server', [], N)` or `('client', [], N)` at
`tests/test_load_stalls.py:344`; for the read back a `Counter` that holds
`'answered'` and one or both of `'StoreBusy(connection)'` and
`'StoreBusy(statement)'`, in any order and nothing else (no `'none'`, no other
error), at `tests/test_read_back_after_the_drain.py:89`. That signature cannot tell
a stall of more than two seconds from the regression the test was written to catch
(most reads refused as `StoreBusy(connection)` within a millisecond): 0.5.2's test
records no timing, and a cap on the refusals would be arbitrary, since one stall can
span several waves of reads. It is accepted because the code under proof is the
fixed 0.5.2, and a test that fails every time still fails all three attempts. When that is a run's only
failure, in that way, the job runs the test again alone and
serially, in the same checkout and settings, at most three times and stopping at
the first pass. Each attempt's report is kept beside the run's, as
`run-N.rerun-K.json`, and sealed with it. A pass counts as the test's pass, in
ordinary and expanded cells alike, so the pairs and the recorded digests compare as
before. In an expanded cell an attempt's layout report must name the same template
and the test's cohort, with no problem; its opens and catalogs are not reconciled as
the whole run's are, because the hook already reports an open off the template as a
problem or as another cohort, which that check refuses. The summaries, `proof.json` and `verified.json` name the test, why it ran
again and how each attempt ended. Any other failure, the same test failing another
way, three failed attempts or a missing attempt report fails the cell. The rules are
for 0.5.2 alone: with another release pinned in `tests/support/older.py` the proof
refuses to run until they are removed.

The rules do not add up: a run in which two of the tests fail has two failures, and the
cell fails, as with any two. Each rule was reviewed for its own race, as a run's
only failure; a run's attempts, their files and the summary's record are those of
one test; and the races are rare apart (once in several runs each), so a run
with both is better run again whole than passed by two sets of attempts.

### What the runner must match, and what differs

Before its hour of tests each job refuses any other interpreter, installed
dependency or test than the recorded CI inventory ([0.6.0's](e6-trials/candidate-0.6.0/))
of the same tree. The rest of this section is 0.5.2's
([inventory](e6-trials/candidate-0.5.2/)). Its source digest is reproduced by the
[values seen on 16 December](e6-trials/released-0.5.2/environment.json) in the
local container, Python 3.12.16 among them, so the two environments had the same
interpreter version, packages and 26,798 tests. macOS names nine tests
otherwise. The Postgres client is 16.x, as the server: an 18.x server or a 16.x
client beside one is another environment.

| | Recorded CI inventory | Local runs of 16 December | This workflow |
| --- | --- | --- | --- |
| System | `ubuntu-latest` | Debian, Linux ARM64 | `ubuntu-26.04` |
| Workers | 4 | 2 | 4 |
| Network | Open | Isolated namespace | Open |
| Docker on the machine | Yes | Not recorded | Yes |
| PgBouncer and lock check | Yes | No | Yes |
| SQLite alone, passed and skipped | 21,644 and 5,154 | 21,645 and 5,153 | 21,644 and 5,154 (run 50170957509) |
| With Postgres, passed and skipped | 26,640 and 158 | 26,300 and 498 (run 1) | 26,640 and 158 (run 50170957509) |

Postgres is the image the installs ship, by digest, with the settings of CI's
job `test` (`fsync`, `synchronous_commit`, `full_page_writes` and `autovacuum`
off, 400 connections). The local container's settings were not saved with its
evidence, so they cannot be compared. The workflow keeps its own. The results
digest differs from the local one for the reasons above.

## Focused checks

The dependency merge is `67a9e537`. Test-first commit `c3276b09` failed collection
on the missing driver. The collector landed in `ac0fd50d`. The synthetic controls
include an in-process pytest session, pytest report serialization with simulated
workers and a small Git history with a hidden tracked edit. Python 3.12.12 passed
56 targeted tests locally with `-n0`. Ruff lint, formatting and mypy passed on the
three files. The local run used an existing bridge development interpreter with
this checkout first on the import path. Equivalent commands from a synced bridge
are below. No real predecessor interpreter, xdist worker, Postgres, container or
full suite was run for these checks.

```sh
set -- scripts/previous_suite.py tests/support/previous_suite.py tests/test_previous_suite.py \
  tests/support/previous_suite_child.py tests/test_previous_suite_children.py
uv run --offline --frozen pytest -n0 -p no:cacheprovider tests/test_previous_suite.py
uv run --offline --frozen pytest -n0 -p no:cacheprovider tests/test_previous_suite_children.py
uv run --offline --frozen ruff check "$@"
uv run --offline --frozen ruff format --check "$@"
uv run --offline --frozen mypy --explicit-package-bases "$@"
```
