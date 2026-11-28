# Baselines

What a request costs the database, as numbers the tests and the benchmark hold the code to.
All three are counts of round trips to Postgres or decisions a second on synthetic data.

| File | What it holds | What holds the code to it | How it is written |
|---|---|---|---|
| `round_trips.json` | One request of each kind on the demo agent: its round trips, its sessions, and the statements it runs between taking the chain's lock and its commit | `uv run pytest tests/test_round_trips.py`, exactly: a figure that rose fails, and so does one that fell, saying what to write here | By hand, or `MENDARI_ROUND_TRIPS=update uv run pytest tests/test_round_trips.py -n0` |
| `lock_ratchet.json` | For each function that opens an exclusive session, the most statements one of its sessions ran under the lock, over the whole suite | `MENDARI_LOCK_RATCHET=check uv run pytest -n 6`: a site over its figure, or not in the file, fails the run | `MENDARI_LOCK_RATCHET=update uv run pytest -n 6`, on Postgres |
| `bench_chain.json` | Decisions a second through the HTTP route with the database 0, 1 and 5 ms away, straight to Postgres and through PgBouncer | `uv run python scripts/bench_chain.py --check tests/baselines/bench_chain.json`: a round-trip count that rose, or decisions a second at 1 or 5 ms that fell by more than the file's tolerance | `uv run python scripts/bench_chain.py --runs 5 --json tests/baselines/bench_chain.json`, on a quiet machine |

Each needs `MENDARI_TEST_DATABASE_URL` (Mendari's own test container); the pooler rows and tests
need `MENDARI_TEST_POOLER_URL` too. `CLAUDE.md` has the commands.

**A round trip** is one request sent to the database and its answer waited for: a statement,
and also a `BEGIN`, a `COMMIT` and the pool's check of the connection it hands out
(`tests/support/round_trips.py`). **Under the lock** counts the statements an exclusive session
runs between the statement that takes the audit chain's lock and its commit; the lock is held
one round trip longer, for the commit.
