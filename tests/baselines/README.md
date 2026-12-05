# Baselines

What a request costs the database, as numbers the tests and the benchmark hold the code to: round
trips to Postgres, statements run under the audit chain's lock, and decisions a second. All of
them are taken on synthetic data (the demo agent's own example messages).

| File | What it holds | What holds the code to it | How it is written |
|---|---|---|---|
| `round_trips.json` | One request of each kind on the demo agent, through the HTTP route: its round trips, its sessions, and the statements it runs between taking the chain's lock and its commit | `uv run pytest tests/test_round_trips.py`, exactly: a figure that rose fails and says which; one that fell fails too and says what to lower it to, so that a gain is kept | `MENDARI_ROUND_TRIPS=update uv run pytest tests/test_round_trips.py -n0`, or by hand: a ceiling is tightened by editing this file alone |
| `lock_ratchet.json` | For each function of the product that opens an exclusive session, by module and qualified name, the most statements one of its sessions ran under the lock over the whole suite | `MENDARI_LOCK_RATCHET=check uv run pytest -n 6`: a site over its figure, or not in the file, fails the run with the list | `MENDARI_LOCK_RATCHET=update uv run pytest -n 6`, on a run of the whole suite on Postgres |
| `bench_chain.json` | Decisions a second through the HTTP route of real server processes, signed in, with the database 0, 1 and 5 ms away, straight to Postgres and through PgBouncer; for each setting a caller's p50 and p95, the lock's hold and wait, and a decision's round trips; at 1 and 5 ms, each figure's `tolerance` | `uv run python scripts/bench_chain.py --check tests/baselines/bench_chain.json`, which measures the median of three runs: a round-trip count that rose, or a figure at 1 or 5 ms that fell by more than its own tolerance (a figure whose is `null` is reported only) | Five one-run measurements (`--json`) taken apart at quiet moments, then `scripts/bench_chain.py --merge` of them `--json tests/baselines/bench_chain.json`: each figure's tolerance is its own runs' spread |
| `bench_chain_ci.json` | The same, measured by CI's `round-trips` job on its runners (four processors each) | That job: `scripts/bench_chain.py --check tests/baselines/bench_chain_ci.json`, the median of three runs | `--merge` of the job's own measurements (its `bench-chain` artifact, one a run) of this branch's code, `--floor 0.13`: no figure is held tighter than runners differ from one another |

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
follow the machine, so CI holds its runners to a runner's own baseline, `bench_chain_ci.json`.
The round trips are the same on any machine, and both files hold them exactly.

**What each check lets pass** (re-check 8, N8-2: every figure was held to the widest spread of
any, a fifth, and CI's to 40%, so the figures that measure the chain's lock could fall a fifth
and pass). Each figure is held to its own runs' spread, rounded up to the next percent and at
least 5%; one whose runs spread wider than 15% is not steady, and is reported only, as the 0 ms
figures are. A check measures the median of three runs, so that one run's dip on a shared
machine is not read as the code's.

- **This machine** (`bench_chain.json`: five runs taken apart over 26 minutes at a load of 2 to
  7, by fix 10, merged again by fix 11 with each figure's own tolerance). At 1 ms the eight-caller
  figures, which the chain's lock bounds, pass a fall of 6% and 7% straight, 5% through
  PgBouncer; at 5 ms the eight-caller figures 7%, one caller 10% straight and 11% through
  PgBouncer. One caller at 1 ms (its runs 22% and 24% apart) is reported only.
- **CI** (`bench_chain_ci.json`: nine runs of the `round-trips` job on this branch's code, merged
  with `--floor 0.13`). At 5 ms every figure passes a fall of 13%: its nine runs agree within 4%
  to 8%, but a day's twenty measurements of the job, every branch's, spread up to 12.1% at 5 ms,
  since each run is a different runner. At 1 ms no figure is held: on four processors its runs
  spread 17% to 28% (up to 55% over the twenty), and are reported. So CI catches a change that
  slows the chain's lock by more than 13% at 5 ms; this machine's check, the smaller ones and
  those at 1 ms.
