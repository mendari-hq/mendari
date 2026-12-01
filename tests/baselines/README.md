# Baselines

What a request costs the database, as numbers the tests and the benchmark hold the code to: round
trips to Postgres, statements run under the audit chain's lock, and decisions a second. All of
them are taken on synthetic data (the demo agent's own example messages). And what the tests
themselves are held to: the code they run, and the changes to the gate code they notice.

| File | What it holds | What holds the code to it | How it is written |
|---|---|---|---|
| `round_trips.json` | One request of each kind on the demo agent, through the HTTP route: its round trips, its sessions, and the statements it runs between taking the chain's lock and its commit | `uv run pytest tests/test_round_trips.py`, exactly: a figure that rose fails and says which; one that fell fails too and says what to lower it to, so that a gain is kept | `MENDARI_ROUND_TRIPS=update uv run pytest tests/test_round_trips.py -n0`, or by hand: a ceiling is tightened by editing this file alone |
| `lock_ratchet.json` | For each function of the product that opens an exclusive session, by module and qualified name, the most statements one of its sessions ran under the lock over the whole suite | `MENDARI_LOCK_RATCHET=check uv run pytest -n 6`: a site over its figure, or not in the file, fails the run with the list | `MENDARI_LOCK_RATCHET=update uv run pytest -n 6`, on a run of the whole suite on Postgres |
| `bench_chain.json` | Decisions a second through the HTTP route of real server processes, signed in, with the database 0, 1 and 5 ms away, straight to Postgres and through PgBouncer; for each setting a caller's p50 and p95, the lock's hold and wait, and a decision's round trips | `uv run python scripts/bench_chain.py --check tests/baselines/bench_chain.json`: a round-trip count that rose, or decisions a second at 1 or 5 ms that fell by more than the file's tolerance | `uv run python scripts/bench_chain.py --runs 5 --json tests/baselines/bench_chain.json`, on a quiet machine: the tolerance is the widest spread of those runs |
| `coverage.json` | Branch coverage of the package and of each part of it (a subpackage, or a module directly under `mendari`): the share of statements the suite runs and of branches it takes, as floors; `margin`, the room `--update` leaves under a measurement (`points`, or `count` statements or branches more unrun, whichever is more); `slack`, how far under the floor `--update` would write a floor may sit; and the lines a pull request touches: the share that must run (`changed.threshold`), and the files where every one must, and every line of the whole file (`changed.complete`, the gate code) | `uv run python scripts/check_coverage.py`, on CI's job `coverage`, from what the parts of the job `coverage-run` ran (the 3.12 suite on SQLite and Postgres, in three parts side by side, the subprocesses its tests start included): a figure under its floor, a part with no floor, a file of the package not measured, a line or branch of the gate code not run or excluded, or the lines a change touched under the threshold, fails; a floor more than `slack` under the one `--update` would write fails on main and is a notice on a pull request (`--pull-request`). `tests/test_coverage_floors.py` fails a floor lower than the merge base held (with the branch the change merges into), or lowered for a reason an earlier change gave, and so `slack` or `margin` raised | `uv run python scripts/check_coverage.py --update --report coverage.json`, on the JSON report the job `coverage` keeps (its artifact `coverage-report`): each figure less its margin, never under the floor there |
| `mutation.json` | The gate code's mutation score's floor (`core/policy.py`, `core/spec.py`); each mutant recorded as equivalent: its function, the text it takes out and puts in, which of the identical mutations of that function it is, why no caller can tell it from the code, the code that reason rests on beyond its function (`rests_on`) and the hash of all of it (`hash`); and each function mutmut makes no mutant of, with why and its hash (`unmutated`) | `uv run python scripts/check_mutants.py` after `uv run mutmut run`, on CI's job `mutation`: a survivor not recorded, a record a test kills or that matches no mutant, a record whose code changed since its reason was checked or that rests on code its function neither reaches nor is reached by, a function with no mutant and no record, a verdict that is not killed or survived (a crash of mutmut's runner among them), or a score under the floor, fails, each named. A mutant whose tests mutmut stopped at its limits is run again alone and judged by that run, within a budget of time (`--budget`; CI's job gives what is left of its own), and one not run again within it fails, named (so do more than 15 stopped, none run again); one that hangs there too fails unless `hangs` records it, with the loop it makes endless, as an equivalent is recorded. With `--base` (a pull request's run) each record the change adds is listed for its reviewer. `tests/test_mutation_score.py` fails a stale or unrelated record in the job `test` too, a floor lower than the merge base held, and a record the merge base did not hold whose code it held as it is | By hand, with the reason, the code it rests on and the hash `check_mutants.py` names; the reviewer of the change checks each record |

The first three need `MENDARI_TEST_DATABASE_URL` (Mendari's own test container); the pooler's
rows and tests need `MENDARI_TEST_POOLER_URL` too. `CLAUDE.md` has the commands.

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
follow the machine: CI holds a runner to this file with a far wider tolerance
(`--tolerance 0.4`, the `round-trips` job), and keeps its measurement as the job's artifact,
from which five runs make a runner's own baseline (`scripts/bench_chain.py --merge`). The round
trips are the same on any machine.
