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
| `bench_chain.json` | Decisions a second through the HTTP route of real server processes, signed in, with the database 0, 1 and 5 ms away, straight to Postgres and through PgBouncer; for each setting a caller's p50 and p95, the lock's hold and wait, and a decision's round trips; at 1 and 5 ms, each figure's `tolerance` | `uv run python scripts/bench_chain.py --check tests/baselines/bench_chain.json`, which measures the median of three runs: a round-trip count that rose, or a figure at 1 or 5 ms that fell by more than its own tolerance (a figure whose is `null` is reported only) | Five one-run measurements (`--json`) taken apart at quiet moments, then `scripts/bench_chain.py --merge` of them `--json tests/baselines/bench_chain.json`: each figure's tolerance is its own runs' spread |
| `bench_chain_ci.json` | The same, measured by CI's `round-trips` job on its runners (four processors each) | That job: `scripts/bench_chain.py --check tests/baselines/bench_chain_ci.json`, the median of three runs | `--merge` of the job's own measurements (its `bench-chain` artifact, one a run) of this branch's code, `--floor 0.13`: no figure is held tighter than runners differ from one another |
| `coverage.json` | Branch coverage of the package and of each part of it (a subpackage, or a module directly under `mendari`): the share of statements the suite runs and of branches it takes, as floors; `margin`, the room `--update` leaves under a measurement (`points`, or `count` statements or branches more unrun, whichever is more); `slack`, how far under the floor `--update` would write a floor may sit; and the lines a pull request touches: the share that must run (`changed.threshold`), and the files where every one must, and every line of the whole file (`changed.complete`, the gate code) | `uv run python scripts/check_coverage.py`, on CI's job `coverage`, from what the parts of the job `coverage-run` ran (the 3.12 suite on SQLite and Postgres, in three parts side by side, the subprocesses its tests start included): a figure under its floor, a part with no floor, a file of the package not measured, a symlink in the package, a line or branch of the gate code not run or excluded, a statement of the package that cannot run (code Python's compiler drops, which coverage.py counts nowhere, but a `yield` that only makes a generator, and code only `python -O` runs), or the lines a change touched under the threshold (code it only moved, 20 letters and digits of it or more, not counted), fails; what it cannot read as git and Python both read it (git's output otherwise than asked, a file that begins with a byte order mark or holds a carriage return no newline follows) is refused in words, exit status 2, and so are a package whose Python on disk is not HEAD's byte for byte (whatever git's index says; `--history` holds it too), a change the move rule would give two verdicts (it decides each in git's order of its files and in the reverse), and a run with Python's optimizations on; a floor more than `slack` under the one `--update` would write fails on main and is a notice on a pull request (`--pull-request`). `tests/test_coverage_floors.py` fails a floor lower than the merge base held (with the branch the change merges into), or lowered for a reason an earlier change gave, and so `slack` or `margin` raised | `uv run python scripts/check_coverage.py --update --report coverage.json`, on the JSON report the job `coverage` keeps (its artifact `coverage-report`): each figure less its margin, never under the floor there |
| `mutation.json` | The gate code's mutation score's floor (`core/policy.py`, `core/spec.py`, `core/workflow_runs.py`); each mutant recorded as equivalent: its function, the text it takes out and puts in, which of the identical mutations of that function it is, why no caller can tell it from the code, the code that reason rests on beyond its function (`rests_on`) and the hash of all of it (`hash`); and each function mutmut makes no mutant of, with why and its hash (`unmutated`) | `uv run python scripts/check_mutants.py` after `uv run python scripts/run_mutmut.py` (never `mutmut run` alone, which leaves out the arguments of `len` and `isinstance` and an f-string's words: its `mutants/` fails), on CI's job `mutation`: a survivor not recorded, a record a test kills or that matches no mutant, a record whose code changed since its reason was checked or that rests on code its function neither reaches nor is reached by, a function with no mutant and no record, a verdict that is not killed or survived (a crash of mutmut's runner among them), or a score under the floor, fails, each named. A verdict is taken from a session only as the session's own report confirms it (`tests/support/mutant_sessions.py`: pytest's exit status, how many tests failed, how long it ran), never from an exit code alone; an unconfirmed one is run again alone. A mutant whose tests mutmut stopped at its limits is run again alone and judged by that run, within a budget of time (`--budget`; CI's job gives what is left of its own), and one not run again within it fails, named (so do more than `MOST_RUN_AGAIN` stopped, none run again); one that hangs there too fails unless `hangs` records it, with the loop it makes endless, as an equivalent is recorded. With `--base` (a pull request's run) each record the change adds is listed for its reviewer. `tests/test_mutation_score.py` fails a stale or unrelated record in the job `test (3.12)` too (whose whole suite holds it; `test (3.11)` and `test (3.13)` run `-m core`), a floor lower than the merge base held, and a record the merge base did not hold whose code it held as it is | By hand, with the reason, the code it rests on and the hash `check_mutants.py` names; the reviewer of the change checks each record |
| `mutation_job.json` | CI's job `mutation` in the runs recorded for its limits, as GitHub records each: the job's seconds and its two steps', mutmut's and the check's, the mutants, those mutmut stopped, and `test (3.12)`'s seconds beside it; and what one stopped mutant adds to the job (`per_stopped_mutant`) | `tests/test_mutation_score.py`: `MOST_RUN_AGAIN` stopped mutants, added to the longest job recorded in which none stopped, end before the check's budget does, and within mutmut's step's limit from its longest step; each run's figures are whole seconds, its steps within its job | By hand, a run at a time, as its `update` says (`gh api .../actions/runs/<run>/jobs` and the job's log) |
| `postgres.json` | The Postgres the installs ship, which CI's tests run on: its image by digest, and what that server says of itself, `SHOW server_version` and the platform `SELECT version()` names | `tests/test_supply_chain.py`: every Postgres image a YAML file of the repository (its workflows, actions and compose files), a Dockerfile or `CLAUDE.md`'s command names is this one (a plain search of the files); and `tests/conftest.py`: wherever the suite runs on Postgres, each session first asks the server both and stops unless it says these | By hand, when the installs move, as its `update` says: the image, then the two figures read from it |

The first four need `MENDARI_TEST_DATABASE_URL` (Mendari's own test container, on the image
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
- **CI** (`bench_chain_ci.json`: nine runs of the `round-trips` job on this branch's code, merged
  with `--floor 0.13`). At 5 ms every figure passes a fall of 13%: its nine runs agree within 4%
  to 8%, but a day's twenty measurements of the job, every branch's, spread up to 12.1% at 5 ms,
  since each run is a different runner. At 1 ms no figure is held: on four processors its runs
  spread 17% to 28% (up to 55% over the twenty), and are reported. So CI catches a change that
  slows the chain's lock by more than 13% at 5 ms; this machine's check, the smaller ones and
  those at 1 ms. Its round trips are ADR-0033's stage 1's: a decision's are the same on any
  machine, so the two files hold the same counts, row by row (`tests/test_bench_chain.py`), and
  CI fails a round trip that comes back; they were tightened by hand to this machine's, as a
  ceiling is. Its decisions a second are still main's before stage 1, without the install's
  shape, until the job's own runs of stage 1 are merged into it: until then CI lets stage 1's
  rate fall back as far as main's, and only this machine's check holds it.
