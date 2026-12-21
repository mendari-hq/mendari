# Baselines

What a request costs the database, as numbers the tests and the benchmark hold the code to: round
trips to Postgres, statements run under the audit chain's lock, and decisions a second. All of
them are taken on synthetic data (the demo agent's own example messages). And what the tests
themselves are held to: the code they run, the changes to the gate code they notice, and the
Postgres they run on.

| File | What it holds | What holds the code to it | How it is written |
|---|---|---|---|
| `round_trips.json` | One request of each kind on the demo agent, through the HTTP route: its round trips, its sessions, and the statements it runs between taking the chain's lock and its commit | `uv run pytest tests/test_round_trips.py`, exactly: a figure that rose fails and says which; one that fell fails too and says what to lower it to, so that a gain is kept | `MENDARI_ROUND_TRIPS=update uv run pytest tests/test_round_trips.py -n0`, or by hand: a ceiling is tightened by editing this file alone |
| `lock_ratchet.json` | For each function of the product that opens an exclusive session, by module and qualified name, the most statements one of its sessions ran under the lock over the whole suite | `MENDARI_LOCK_RATCHET=check uv run pytest -n 6`: a site over its figure, or not in the file, fails the run with the list | `MENDARI_LOCK_RATCHET=update uv run pytest -n 6`, on a run of the whole suite on Postgres |
| `lock_bytes.json`, `lock_rows.json` | For the same sites, the most parameter bytes one session sent under the lock and the most parameters one of its statements carried; and the most rows one session's statements returned under the lock, its opening's and its statements' (rows returned, bookkeeping rows included) | The same run: a site over a figure fails it (bytes past 1% and 64 bytes of room, what a test's data varies by from one run to the next) | Written with `lock_ratchet.json` |
| `lock_shapes.json` | For the same sites, the most statements of each shape (verb and tables: `SELECT store_files`, `UPSERT usage_ledger`, `WRITE decisions,audit_events`) one session ran under the lock | Kept, not held: a shape new or more is said; `tests/test_lock_tables.py` holds the inventory of the tables written under the lock, read from the source, to include every table these shapes write | Written with `lock_ratchet.json` |
| `bench_chain.json` | Decisions a second through the HTTP route of real server processes, signed in, with the database 0, 1 and 5 ms away, straight to Postgres and through PgBouncer; for each setting a caller's p50 and p95, the lock's hold and wait, and a decision's round trips; at 1 and 5 ms, each figure's `tolerance` | `uv run python scripts/bench_chain.py --check tests/baselines/bench_chain.json`, which measures the median of three runs: a round-trip count that rose, or a figure at 1 or 5 ms that fell by more than its own tolerance (a figure whose is `null` is reported only) | Five one-run measurements (`--json`) taken apart at quiet moments, then `scripts/bench_chain.py --merge` of them `--json tests/baselines/bench_chain.json`: each figure's tolerance is its own runs' spread |
| `bench_chain_ci.json` | The same, measured by CI's `round-trips` job on its runners (four processors each) | That job: `scripts/bench_chain.py --check tests/baselines/bench_chain_ci.json`, the median of three runs | `--merge` of the job's own measurements (its `bench-chain` artifact, one a run) of this branch's code, `--floor 0.13`: no figure is held tighter than runners differ from one another |
| `coverage.json` | Branch coverage of the package and of each part of it (a subpackage, or a module directly under `mendari`): the share of statements the suite runs and of branches it takes, as floors; `margin`, the room `--update` leaves under a measurement (`points`, or `count` statements or branches more unrun, whichever is more); `slack`, how far under the floor `--update` would write a floor may sit; and the lines a pull request touches: the share that must run (`changed.threshold`), and the files where every one must, and every line of the whole file (`changed.complete`, the gate code) | `uv run python scripts/check_coverage.py`, on CI's job `coverage`, from what the parts of the job `coverage-run` ran (the 3.12 suite on SQLite and Postgres, in six parts side by side, the subprocesses its tests start included): a figure under its floor, a part with no floor, a file of the package not measured, a symlink in the package, a line or branch of the gate code not run or excluded, a statement of the package that cannot run (code Python's compiler drops, which coverage.py counts nowhere, but a `yield` that only makes a generator, and code only `python -O` runs), or the lines a change touched under the threshold (code it only moved, 20 letters and digits of it or more, not counted), fails; what it cannot read as git and Python both read it (git's output otherwise than asked, a file that begins with a byte order mark or holds a carriage return no newline follows) is refused in words, exit status 2, and so are a package whose Python on disk is not HEAD's byte for byte (whatever git's index says; `--history` holds it too), a change the move rule would give two verdicts (it decides each in git's order of its files and in the reverse), and a run with Python's optimizations on; a floor more than `slack` under the one `--update` would write fails on main and is a notice on a pull request (`--pull-request`). `tests/test_coverage_floors.py` fails a floor lower than the merge base held (with the branch the change merges into), or lowered for a reason an earlier change gave, and so `slack` or `margin` raised | `uv run python scripts/check_coverage.py --update --report coverage.json`, on the JSON report the job `coverage` keeps (its artifact `coverage-report`): each figure less its margin, never under the floor there |
| `mutation.json` | The gate code's mutation score's floor (each file `[tool.mutmut]`'s `only_mutate` names in `pyproject.toml`); each mutant recorded as equivalent: its function, the text it takes out and puts in, which of the identical mutations of that function it is, why no caller can tell it from the code, the code that reason rests on beyond its function (`rests_on`, and `through` what a caller of the function hands its value to) and the hash of all of it (`hash`); and each function mutmut makes no mutant of, with why and its hash (`unmutated`) | `uv run python scripts/check_mutants.py` after `uv run python scripts/run_mutmut.py` (never `mutmut run` alone, which leaves out the arguments of `len` and `isinstance` and an f-string's words: its `mutants/` fails), on CI's job `mutation`: a survivor not recorded, a record a test kills or that matches no mutant, a record whose code changed since its reason was checked or that rests on code its function neither reaches nor is reached by, a function with no mutant and no record, a verdict that is not killed or survived (a crash of mutmut's runner among them), or a score under the floor, fails, each named. A verdict is taken from a session only as the session's own report confirms it (`tests/support/mutant_sessions.py`: pytest's exit status, how many tests failed, how long it ran), never from an exit code alone; an unconfirmed one is run again alone. A mutant whose tests mutmut stopped at its limits is run again alone and judged by that run, within a budget of time (`--budget`; CI's job gives what is left of its own), and one not run again within it fails, named (so do more than `MOST_RUN_AGAIN` stopped, none run again); one that hangs there too fails unless `hangs` records it, with the loop it makes endless, as an equivalent is recorded. With `--base` (a pull request's run) each record the change adds is listed for its reviewer. `tests/test_mutation_score.py` fails a stale or unrelated record in the check `test (3.12)` too (one of whose suite's parts holds it; `test (3.11)` and `test (3.13)` run the core tests), a floor lower than the merge base held, and a record the merge base did not hold whose code it held as it is, but of a function in a module it did not mutate | By hand, with the reason, the code it rests on and the hash `check_mutants.py` names; the reviewer of the change checks each record |
| `mutation_job.json` | CI's job `mutation` in the runs recorded for its limits, as GitHub records each: the job's seconds and its two steps', mutmut's and the check's, the mutants, those mutmut stopped, and `test (3.12)`'s seconds beside it (the whole suite's, from its first part's start once it runs in parts); and what one stopped mutant adds to the job (`per_stopped_mutant`) | `tests/test_mutation_score.py`: `MOST_RUN_AGAIN` stopped mutants, added to the longest job recorded in which none stopped, end before the check's budget does, and within mutmut's step's limit from its longest step, also at the size the gate code has now (the longest of the runs of the most mutants, at its time for each); each run's figures are whole seconds, its steps within its job | By hand, a run at a time, as its `update` says (`gh api .../actions/runs/<run>/jobs` and the job's log) |
| `postgres.json` | The Postgres the installs ship, which CI's tests run on: its image by digest, and what that server says of itself, `SHOW server_version` and the platform `SELECT version()` names; and, as `hosted`, the same of the hosted deployment's (Neon's PostgreSQL 18), which only CI's job `postgres-hosted` runs on (`MENDARI_TEST_POSTGRES=hosted`) | `tests/test_supply_chain.py`: every Postgres image a YAML file of the repository (its workflows, actions and compose files), a Dockerfile or `CLAUDE.md`'s command names is this one (a plain search of the files); and `tests/conftest.py`: wherever the suite runs on Postgres, each session first asks the server both and stops unless it says these | By hand, when the installs move, as its `update` says: the image, then the two figures read from it |

The round trips', the lock's and the bench's files need `MENDARI_TEST_DATABASE_URL` (Mendari's own test container, on the image
`postgres.json` records); the pooler's rows and tests need `MENDARI_TEST_POOLER_URL` too.
`CLAUDE.md` has the commands.

**The checks' threat model.** The checks are for honest contributors, who make mistakes, and
CI's clean checkout of a change is the authority: what a check finds there is its verdict. An
honest change that gets a wrong verdict is a defect of the check, and is fixed. A change
written on purpose to get around a check is a matter for code review, not for the check. So a
figure a test holds is data in this folder, read as data, never a number read out of a sentence;
and a check holds a property where it matters (the Postgres the suite runs on is asked what it
is) rather than read every way a file could be written to reach it.

**A round trip** is one request sent to the database and its answer waited for: a statement,
and also a `BEGIN`, a `COMMIT` and the pool's check of the connection it hands out
(`tests/support/round_trips.py`). **Under the lock** counts the statements an exclusive session
runs between the statement that takes the audit chain's lock and its commit; the lock is held
one round trip longer, for the commit.

**When code moves.** The ratchet names a site by the module and the qualified name of the
function that opens the session, never by line: a function moved or renamed is a new site and
its old name is never seen. After such a change, write `lock_ratchet.json` again from a run of
the whole suite and read the diff: the figures should be the same under the new names.

**Where `bench_chain.json` was taken.** Its `machine` and `load` say so. Decisions a second
follow the machine, so CI holds its runners to a runner's own baseline, `bench_chain_ci.json`.
The round trips are the same on any machine, and both files hold them exactly.

**Two figures raised with `tests/test_erased_actions.py`**, whose decisions are larger than any
the suite had erased or reviewed on Postgres; the code sends no more than it did. Main's product
code (`ec174d23`) was run with those tests and gave the same two figures, test by test, on
Mendari's Postgres 16 test server:

- `_Retention.erase_input`, 2,176 to 2,308 bytes: a decision that keeps its input and two held
  actions' texts, erased together.
- `_Review.resolve_review`, 55 to 56 parameters in a statement: such a decision's review, sent
  with an idempotency key.

**One site raised with `tests/test_recovery_lane.py`**, whose sweep takes two notes where the suite
had only ever taken one; the code sends no more than it did. Main's product code (`3c843a76`) was
run with a sweep of two notes and gave the same three figures, on Mendari's Postgres 16 test
server:

- `_Retention.erase_later_notes`, 387 to 772 bytes, 11 to 22 parameters in a statement and 7 to 9
  rows: each note it takes sends its own row and event, in the same one statement.

**Two rows of `round_trips.json` raised with `tests/test_unreadable_texts.py`** (ADR-0027, point
5): a review reads the decision's notes and opens them just before it takes the chain's lock, so
that it releases no kept text nobody can read. That is one session and two round trips more (the
pool's check of the connection and the one read). The statements under the lock are the same, 1,
and no note is opened there. Each was measured with `tests/test_round_trips.py` on main
(`f6801e69`) and here, direct and through PgBouncer, on Mendari's Postgres 16 test server:

- `review/open/off`, 3 to 5 round trips and 1 to 2 sessions.
- `review/signed-in/encrypt`, 7 to 9 round trips and 2 to 3 sessions.

**Three opening rows raised with `mendari-engine/6`** (batch 5, notes/plans/e6-engine-6.md).
Each is the catalog an open reads under the lock, one row for each object of both stores in the
schema, and each was measured on main (`1bdee3fe`) and on this branch, test by test, on
Mendari's Postgres 16 test server (`MENDARI_LOCK_RATCHET=update`, the test alone):

- `_Base.__init__ [open]`, 316 to 317: `test_layout_hook.py::test_a_catalog_this_release_makes_itself_is_told_from_any_other[zero-postgres]`
  read 315 rows on main and 317 here, the two queue indexes `/6` makes in its revision 0.
- `RegistryStore.__init__ [open: schema]`, 303 to 305: `test_registry_migration.py::test_migrating_a_registry_beside_an_engine_preserves_the_signed_engine_log[postgres]`,
  303 and 305: the registry's open reads the engine's catalog beside it, which holds the same
  two indexes.
- `_Base.__init__ [open: schema]`, 297 to 314: `test_layout_bridge.py::test_mounted_stores_have_distinct_layouts_and_share_the_rate_table[postgres-4-5]`
  opened its `/5` engine without migrating it on main (1 row), and migrates it to `/6` here: it
  reads the catalog it found, `/5`'s and the registry's at `/4`, 314 objects
  (`tests/test_queue_layout_postgres.py` counts them), the most a migrating open has found. 297
  was the most of a migration to `/5`, from an older mark with fewer objects.

**The bench is metered since E3's batch 1, its two baselines not yet.** From batch 1 the
bench's agent service reports each call's usage (`tests/support/metered.py`), so every
decision's record also upserts its priced row of `usage_ledger` (one hot row a setting: today,
`default`, `agent`, `decision`) in the record's one write, and each setting checks that the
ledger holds one priced call for each decision it answered. `bench_chain.json` and
`bench_chain_ci.json` below were measured before that, on the unmetered agent. The round trips
they hold are unchanged by it (a metered decision is 19 round trips, 5 sessions, 1 statement
under the lock, as `round_trips.json`'s `METERED` scenario holds, the same as `AUTO`'s), so the
counts stay exact; the throughput figures are read against a lighter workload until both are
measured again (this machine's when it is quiet, CI's from the `bench-chain` artifacts of the
branch that merges batch 1). The difference is one more row in the write the chain's lock
waits for, of a few hundred bytes, and one row every decision of a setting updates: if a check
fails on throughput before they are measured again, measure first, and read that difference
before reading the code's.

**What each check lets pass** (re-check 8, N8-2: every figure was held to the widest spread of
any, a fifth, and CI's to 40%, so the figures that measure the chain's lock could fall a fifth
and pass). Each figure is held to its own runs' spread, rounded up to the next percent and at
least 5%; one whose runs spread wider than 15% is not steady, and is reported only, as the 0 ms
figures are. A check measures the median of three runs, so that one run's dip on a shared
machine is not read as the code's.

- **This machine** (`bench_chain.json`: ADR-0033's stage 1, one measurement of five runs,
  `--runs 5`, from its own commit with the tree clean (`machine.dirty`), over 17 minutes at a
  load of 5.1 to 8.3 on 2026-12-06, with the one-machine install's shape at 0 ms: 28 callers on
  the install's own capacity). Every eight-caller figure at 1 and 5 ms is held, as a baseline
  must hold it, so a measurement that leaves one reported only is set aside: the first from the
  commit, at loads of 6.1 to 9.4, whose eight callers at 1 ms straight spread 29% (one run, at
  a load spike, fell 22%). Two measurements of the tree before it was committed are replaced
  too, one of them set aside at loads of 6 to 17, where it spread up to 24% at 1 ms. At 5 ms
  eight callers pass a fall of 5% to 7% (their runs 0.9% to 6.6% apart) and one caller 12%
  straight and 10% through PgBouncer; at 1 ms eight callers pass 9% to 15% (8.6% to 14.6%
  apart), and one caller is reported only (`REPORTED_ONLY`: it follows the machine's load).
  Main's before it: five runs taken apart over 26 minutes at a load of 2 to 7 (fix 10, merged
  again by fix 11).
- **CI** (`bench_chain_ci.json`: ADR-0033's stage 1, the `round-trips` job's own measurements
  of it, six of three runs each, 18 runs on six runners from #436's merge to 0.3.3's
  (2026-12-06 and 07), merged with `--floor 0.13`, with the install's shape at 0 ms as this
  machine's). At 5 ms every figure passes a fall of 13%: its 18 runs agree within 5.1% to 8.4%,
  but a day's twenty measurements of the job, every branch's, spread up to 12.1% at 5 ms, since
  each run is a different runner. At 1 ms no figure is held: on four processors its runs spread
  17% to 42%, and are reported. So CI catches a change that slows the chain's lock by more than
  13% at 5 ms; this machine's check, the smaller ones and those at 1 ms. Stage 1 on a runner, at
  5 ms with eight callers: 43.8 decisions a second straight and 43.5 through PgBouncer, where
  main's before it measured 15.8 and 15.6. A decision's round trips are the same on any
  machine, so the two files hold the same counts, row by row (`tests/test_bench_chain.py`), and
  CI fails a round trip that comes back.
