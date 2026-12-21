# E7 local scale harness

This implements the workload portion of [the bounded verification plan](e7-bounded-verification.md).
Every invocation is synthetic, disposable and **non-qualifying**. The engine and
registry are independent profiles. There is no deployment, migration or release
step. The dependency at `b0f11208` identifies itself as 0.5.1 in the fixture.
Production remains at 0.5.0.

The run that can qualify is another command, with a profile of its own:
[the qualifying run](e7-qualifying-run.md).

## Run a single engineering cut

Use a clean shell in this checkout. The runner refuses inherited deployment,
provider, database and Docker settings. There is no target, reset, output path
or existing database option. The engine requires Node 24 and the verifier's
locked dependencies in the local npm cache. It always builds a private copy
with `npm ci --offline --ignore-scripts` and runs **both** offline verifiers.
The registry has no directory export and refuses `--typescript`.

The following example gives the operator a starting command for the first
trial. Adjust the limits to the available machine. They have no bearing on
the acceptance budgets.

```sh
nice -n 10 uv run --frozen --offline python scripts/bench_scale.py \
  --profile engine --backend sqlite --events 100000 --seed 41 \
  --rss-mib 2048 --scratch-mib 4096 --reserve-mib 16384 --worker-seconds 7200
```

Select `--profile registry` for a separate registry trial. To use direct
Postgres select `--backend postgres` on a host with the pinned CI image
already cached. The runner creates one local container with `--pull=never`,
checks the server version and unique loopback port, and removes its own
container on exit. No supplied connection string or pooled connection is used,
unless `--pooled` asks for one (the next section).

The allowed cuts are 100,000, 1,000,000 and 10,000,000 committed rows in
one chain. Run one cut at a time. Inspect both builds and every job, the
available capacity and the observed peaks before budgeting a larger run.
A failed or incomplete trial is a stopping point. There is no automatic
escalation. Use seed 4101 as a separate repeat when the smaller run fits.

### The populated grid

After one caller's five kinds of decision, whose keys have not changed, the
engine's `benchmark` job runs a grid of cells on the same populated copy and
reports it under `grid`. A cell is a number of callers (1, 8), of engine
processes (1, 2), an added delay (0, 1, 5 ms) and a path (`direct`, `pooled`),
named like `direct/1ms/2p/8c`. The callers, the engines, the agent service and
the delay proxy are the ones `scripts/bench_chain.py` uses.

| Store | Cells |
|---|---|
| SQLite | 4, all at 0 ms. A file has no distance and no pooler. This is the local HTTP control. |
| Postgres, direct | 12, and 8 at the 200-event development cut, which leaves out 5 ms |
| Postgres, pooled too | 24, only with `--pooled` |

Each cell first runs its callers flat out, then offers a fixed number of
decisions without a key (64, and 8 at 200 events) on an even schedule at 60% of
what they completed. Latency runs from the **scheduled arrival**, so waiting for
a free caller counts. The cell records what was offered, admitted, completed and
refused, both rates, p50, p95 and p99 with every raw timing, and on Postgres the
measured round trip, round trips, pool and lock waits and holds. After each cell
every answered decision must be in the store once, with nothing beside them. The
usage ledger must have gained one priced call for each (`metered`), and at most
one more for each request **that cell** refused, since a request can be refused
after its provider answered. In a cell that refused some, that many calls metered
twice would pass unseen. In a cell that refused none, not one does, whatever
earlier cells refused. A request that gets no answer fails the job. The chain, log
and note checks at the end of the job count the grid's work.

On Postgres each cell also records `observed_path`, seen and not assumed. The
engines say which process number each of their open connections was given, and
Postgres, asked directly, says which of those are its own processes. A direct
connection's is. PgBouncer gives its clients numbers of its own making. The reader
refuses a cell whose observed path is not the one it is named after.

The pooled path needs a pooler in front of the very server that holds the cut,
so it runs on the repository's two disposable test containers (CLAUDE.md has
their commands), in databases of its own that it drops. `--pooled` reads
`MENDARI_TEST_DATABASE_URL` and `MENDARI_TEST_POOLER_URL`, accepts only a
loopback address for each, and still refuses every other inherited setting.
Without it both are refused as before. That server is shared: its memory has no
limit from this run, and only this run's databases and this machine's free disk
are watched, not the server's own.

```sh
MENDARI_TEST_DATABASE_URL=postgresql://postgres:mendari-test@127.0.0.1:56432/mendari_test \
MENDARI_TEST_POOLER_URL=postgresql://postgres:mendari-test@127.0.0.1:56433/mendari_test \
nice -n 10 uv run --frozen --offline python scripts/bench_scale.py \
  --profile engine --backend postgres --pooled --events 100000 --seed 41 \
  --rss-mib 2048 --scratch-mib 4096 --reserve-mib 16384 --worker-seconds 7200
```

`mendari-bench-scale/2` is the format with the grid. The reader refuses a
complete report that lacks a cell of its store and `paths`, a cell's samples or
any of the five build digests. The trials kept as `/1` are still read by the
earlier rules, and a `/1` report cannot carry a grid. `mendari-bench-data/1`
development reports carry the grid as an additional measurement.

**Limits of these figures.** 64 requests a cell are far below the plan's 1,000
replies, so p99 is the slowest one. Cells run once, in one order, on one copy
that grows by a few decisions a cell. There is no key, replay, link or heavy
input in the grid. The engines' own peak memory is in the sampled group total and
not in `peak_rss_bytes`. Nothing here qualifies, and no grid has been run at
100,000 events or more. On 2026-12-15 one 10,000-event `--pooled` shakedown (a
test-only size override, on a host at load 25 to 40) ran all 24 cells with no
refusal, one statement under the lock in each, and a 45 KB report of the 64 KiB
allowed. It shows the wiring works and its latencies are not evidence.

### Limits and observations

- Supply four positive integer limits. Before starting, free space must cover
  the scratch allowance plus the reserve. Recheck the reserve, logical
  scratch file sizes and available clone space during the run. Include the
  seed, at most one private database beside it, journals, evidence files,
  sort runs, the verifier build and exports. On Postgres also sample the
  container's data directory and filesystem and apply the same RSS budget
  separately as Docker's memory limit.
- Each worker gets its own process group and wall deadline. The parent
  samples group RSS with `ps` and checks disk after half-second waits. On a
  limit breach it stops the group, including any running Node verifier.
  Check OS peak RSS again on completed Python and Node workers. The
  engineering timeout also replaces the short development timeout for
  the verifier subprocess and Postgres clone commands. HTTP client and
  product timeout behavior stays unchanged.
- These are local stop conditions. Samples can miss short peaks, disk scans
  take time, and sampling a process group can count shared pages twice.
  Filesystem cache, host load and other tenants' storage use are uncontrolled.
  The parent and database server are outside the Python worker's peak.
  Keep this separate from dedicated-runner process-tree accounting and the
  proposed [ADR-0041 budgets](../../docs/decisions/ADR-0041-organization-data-and-scale.md).
- Standard error carries one JSON line when a cold stage starts and one
  when it finishes or fails. Standard output carries one bounded JSON
  report (`mendari-bench-scale/2`, `e7-engineering/1`, `qualifying: false`).
  Exit 0 means complete evidence, 1 records failure with a stage, fixed
  reason and earlier `completed` counts, and 2 rejects the invocation.
  Worker logs, request bodies, targets and exception text stay out of the
  report. The measurement and final report limit remains 64 KiB.

## What is checked

Use the original writers, time adapters, sealed synthetic decisions,
reviews, workflow links, rotation, claims, signed submissions and complete
single-event operations at the cut. Count rows directly. The bridge and one
introduction add two log leaves. A cold log writer has a finite turn budget
for both the historical walk and the outstanding events, including the
final turn after a full batch.

The engineering and 10,000-event engine cuts create 64 organizations.
Of their decisions, 80% belong to `e7-00`, 10% to `e7-01` and the rest to
61 others. Workflow pairs stay together. The small-owner cycle wraps before
`e7-62`, which has just one pair. `e7-63` stays empty. The 200-event control
keeps its original four organizations.

Engineering reserves the live multipart control after the traffic, since
400,000 simulated seconds can elapse after the expiry boundary. The two
expired keys still expire together. The development generator keeps its
original draw order.

Two fresh workers build and verify the exact same manifest. Stream the
tables from a single snapshot per image using SQLite iteration or a named
Postgres cursor with 256-row fetches. Preserve the canonical row encoding
including the digest of binary fields. Sort 16,384 SHA-256 values at a
time, store only 32-byte digests in private runs, and merge at most 16
runs at once. Hash the exact ordered JSON array of hexadecimal strings,
including duplicates and the empty array. Stream ordered survivor keys
and queue expectations too. The queue's digest still covers the full
ordered list. The HTTP worker retains only the requested pages, deep
page and summary counters.

Count actual note references in the image and compare them with both
the note rows and the writer's event mix. Require exact checked and erased
counts and zero unchecked notes on both builds, full verification, queue,
benchmark, purge and interrupted recovery. The benchmark adds one note per
new decision, including warm-up. A checkpoint tail cannot check notes.
Every recovery includes the first committed input batch. Record totals and
first, middle and last committed batch measurements per kind in engineering
mode. Development retains all batch samples.

Each measured job gets a new interpreter and a private clone of the verified
seed. The seed worker has exited and SQLite sidecars must be absent before
a file is copied. Postgres uses a template database. Drop each private
clone and its worker directory after the worker exits, keeping the seed
and queue witness to the end. Check the starting count and head once before
the cold full and tail calls. No table image or warm-up verification runs
in those workers. Database preparation and observed worker wall time are
separate from the operation's elapsed time. Build validation is warm.
The export worker times directory creation and Python verification separately
in the same interpreter. Node verification includes startup in its own
process. Queue and decision requests go through the real local HTTP service.

## Development compatibility and checks

Use Bash or Zsh for the commands below.

The development CLI still accepts only 200 or 10,000 events. Its report
remains `mendari-bench-data/1` with recipe `e7-development/1`. Additional
measurement fields retain the full verification counts. The reader now
requires this evidence. Historical extracts remain untouched.

```sh
uv sync --frozen --offline
for events in 200 10000
do
  nice -n 10 .venv/bin/python scripts/bench_data.py --backend sqlite --profile engine --events "$events" --seed 41 --typescript
  nice -n 10 .venv/bin/python scripts/bench_data.py --backend sqlite --profile registry --events "$events" --seed 41
done
.venv/bin/ruff check scripts/bench_{data,scale}.py tests/support/bench_{data,scale}*.py tests/test_bench_{data,scale}*.py
.venv/bin/ruff format --check scripts/bench_{data,scale}.py tests/support/bench_{data,scale}*.py tests/test_bench_{data,scale}*.py
.venv/bin/mypy --strict scripts/bench_{data,scale}.py tests/support/bench_{data,scale}*.py tests/test_bench_{data,scale}*.py
nice -n 10 .venv/bin/python -m pytest -n0 tests/test_bench_data*.py tests/test_bench_scale*.py tests/test_bench_chain.py tests/test_spdx.py tests/test_vocabulary.py tests/test_engineering_standard.py --tb=short --durations=6
```

The focused suite passed 1,158 checks. All 68 harness tests also passed
under subprocess coverage. On SQLite with seed 41, both development cuts
for both profiles reproduced the manifest hashes from `b0f11208`. The
10,000-event engine checked 3,884 notes initially. Each sweep checked
3,364 and accounted for 520 erased, with zero unchecked.

A reduced 14,000-event engineering shakedown at `fc5d3aed` using
a test-only size override exercised owner groups 619 and 629, both builds
and all nine engine jobs. Both offline verifiers accepted 14,002 leaves.
Neither public command accepts that size. PostgreSQL control paths were
tested with doubles only. No 100,000-event or larger trial was run here.

The product verifier, rotation checks and registry can still have their own
memory limits. This change provides no evidence of passing the 1M or 10M
gates, the paired latency, pooled, high-cardinality or soak trials, or
qualification of a shared 16 GiB host.
