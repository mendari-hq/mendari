# Baselines

What a request costs the database, as numbers the tests and the benchmark hold the code to: round
trips to Postgres, statements run under the audit chain's lock, and decisions a second. All of
them are taken on synthetic data (the demo agent's own example messages).

| File | What it holds | What holds the code to it | How it is written |
|---|---|---|---|
| `round_trips.json` | One request of each kind on the demo agent, through the HTTP route: its round trips, its sessions, and the statements it runs between taking the chain's lock and its commit | `uv run pytest tests/test_round_trips.py`, exactly: a figure that rose fails and says which; one that fell fails too and says what to lower it to, so that a gain is kept | `MENDARI_ROUND_TRIPS=update uv run pytest tests/test_round_trips.py -n0`, or by hand: a ceiling is tightened by editing this file alone |
| `lock_ratchet.json` | For each function of the product that opens an exclusive session, by module and qualified name, the most statements one of its sessions ran under the lock over the whole suite | `MENDARI_LOCK_RATCHET=check uv run pytest -n 6`: a site over its figure, or not in the file, fails the run with the list | `MENDARI_LOCK_RATCHET=update uv run pytest -n 6`, on a run of the whole suite on Postgres |
| `bench_chain.json` | Decisions a second through the HTTP route of real server processes, signed in, with the database 0, 1 and 5 ms away, straight to Postgres and through PgBouncer; for each setting a caller's p50 and p95, the lock's hold and wait, and a decision's round trips | `uv run python scripts/bench_chain.py --check tests/baselines/bench_chain.json`: a round-trip count that rose, or decisions a second at 1 or 5 ms that fell by more than the file's tolerance | `uv run python scripts/bench_chain.py --runs 5 --json tests/baselines/bench_chain.json`, on a quiet machine: the tolerance is the widest spread of those runs |

Each needs `MENDARI_TEST_DATABASE_URL` (Mendari's own test container); the pooler's rows and
tests need `MENDARI_TEST_POOLER_URL` too. `CLAUDE.md` has the commands.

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
