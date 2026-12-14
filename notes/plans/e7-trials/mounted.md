# E7 mounted synthetic fixture

This is a starting database for the [E7 request and soak trials](../e7-organization-data-and-scale.md#6-seed-measure-improve-repeat).
It supplies no qualification result for [statement 14](../../../docs/decisions/ADR-0041-organization-data-and-scale.md#4-verification-and-scale).
The command builds and discards synthetic data only. There is no address,
input database, retained seed, reset or output path option.

## Run one development cut

Use a clean shell at the repository root with the locked Python environment
available locally. The runner refuses inherited deployment, provider, database
and Docker settings. Start with file-backed SQLite.

```sh
uv sync --frozen --offline --no-python-downloads
.venv/bin/python -m pytest -n0 tests/test_bench_mounted.py --tb=short
.venv/bin/python scripts/bench_mounted.py --backend sqlite --events 200 \
  --engine-seed 41 --registry-seed 4101 \
  --rss-mib 1024 --scratch-mib 256 --reserve-mib 128 --worker-seconds 120
```

For the parent operator's separate **direct PostgreSQL rerun**, use the
same checkout and offline environment on a host with the CI image in
`tests/baselines/postgres.json` already cached and a local Docker context.
The existing provisioner creates one disposable container with
`--pull=never`, checks its version and exclusive loopback port ownership,
uses fresh template databases for all builds and drops private copies.
No database URL, external credentials or pooler are needed.

```sh
uv sync --frozen --offline --no-python-downloads
.venv/bin/python scripts/bench_mounted.py --backend postgres --events 200 \
  --engine-seed 41 --registry-seed 4101 \
  --rss-mib 1024 --scratch-mib 1024 --reserve-mib 1024 --worker-seconds 300
```

The four limits are local stop conditions for sampled worker group RSS,
scratch, free disk reserve and each worker's wall time. The same RSS limit
also bounds the disposable database container separately. Sampling may miss
peaks or count shared pages twice. The host cache is uncontrolled. The
command never escalates to a larger cut.

## What to compare

- `--events 200` means 200 committed rows in `audit_events` **and** 200 in
  `hub_events`. The bridge and one key introduction give 202 signed leaves
  per log. Sequence numbers can have gaps. Decision counts, log sizes and
  the sum across chains are separate quantities.
- `seed` and `rebuild` open the engine first. `reverse` and `reverse_rebuild`
  open the registry first. Each starts empty, uses one target and runs in
  its own interpreter. The two deterministic generators use independent
  draw streams, clocks, origins and signing keys. The original engine and
  registry writers create the history. The first store takes a synthetic
  rate bucket and the other must observe the same reservation.
- After both writers close, the runner checks the physical catalog against
  both writer pins. It reads all 79 tables and 592 columns from the mounted
  database. The engine's 51 private tables, the registry's 27 private tables
  and the one shared `rate_limits` table have separate row fingerprints.
  A single snapshot on one connection covers every table. The fingerprints
  use the existing canonical row encoding and bounded digest sort.
- Both stores reopen for full verification. The engine checks its signed
  intermediate checkpoint, notes, order, log and readability under the
  current key. The registry checks its signed final checkpoint, rows,
  archives, statements and log. Both signed heads must cover the full cut
  and use the expected root and successor keys. The independent queue
  witness must reconcile to the engine's pending population.
- The four fixture manifests must agree exactly. The `verify` worker then
  repeats the checks on a copy of the closed seed. The runner keeps physical
  storage once per target, outside logical fingerprints. Verification includes
  warm reads following the catalog and image checks. These timings cannot
  stand in for cold verification or request latency.

Standard output is one bounded JSON report. Exit 0 means the evidence is
complete, 1 records a failed stage and 2 rejects the invocation. Compare
`fixture.engine.sha256`, `fixture.registry.sha256`, `fixture.shared.sha256`
and `fixture.sha256` independently of timings. Each worker binds its result
to the existing source digests and a digest of the mounted runner, catalog
inputs and pins. The parent records the full Git revision and whether the
checkout had local changes under `machine.commit` and `machine.dirty`.
When dirty, the commit alone cannot reproduce the source. A revision or
input change during the trial stops the run. `validate_report(report)`
checks the input digests against the current checkout.

## Borrow a private starting copy

```python
from tests.support.bench_mounted import Recipe, prepare
from tests.support.bench_scale_limits import Limits

limits = Limits(rss_mib=1024, scratch_mib=256, reserve_mib=128, worker_seconds=120)
recipe = Recipe(events=200, engine_seed=41, registry_seed=4101)
with prepare(recipe, "sqlite", limits=limits) as trial:
    with trial.copy() as clone:
        assert clone.checks["engine"]["verified_events"] == 200
        assert clone.checks["registry"]["verified_events"] == 200
        assert clone.queue.is_file()
```

Use one `trial.copy()` per independent workload. Each checks both chains and
the complete starting image before yielding. The copy supplies `target`,
`folder`, the private `queue` witness, a detached `fixture`, the two
`engine` and `registry` scenarios at their respective UTC cuts and the
runner's `guard`. Their simulated times can differ. A mixed worker must
choose and record its serving clock and recount expiry at that instant.
Use `clone.settings()` only inside a disposable synthetic
worker. It supplies the active keys after rotation. Keep the target and
settings out of arguments, logs and reports. Use a private pipe, a clean
environment, the existing local-only audit hook and `guard.run` for a
subsequent worker. Close all clients and join the worker inside the copy
context. Leaving that context releases the database, sidecars and worker
directory even on an exception. Leaving the outer context reclaims the seed.

Only the 200-event SQLite control was exercised here. Direct PostgreSQL,
transaction pooling, larger cuts, HTTP load, independent export checks,
retention under load and soak remain open. The fixture changes no runtime,
database layout, writer mark, baseline or release decision.

## Cross-backend development run

At `d446223b` both SQLite and a disposable local Postgres 16.16 container
produced the [same mounted fixture](mounted-pair-200.json). The two profiles
used seeds 41 and 4101. The limits were 1,024 MiB sampled worker RSS,
2,048 MiB scratch, 24,576 MiB free reserve and 300 seconds per worker.
Both opening orders, their independent rebuilds and the final private copy
verified. Each engine and registry reported exactly 200 events and 202
signed leaves. All 60 engine notes were checked, with none erased or
unchecked. The two engines agreed on every logical row digest. The two
registries and the shared rate table agreed too.

The [report comparator](../../../tests/support/mounted_pair.py) checks
the two bounded JSON files against their source fingerprints, checks
every job and verifies exact equality of the recipe and fixture. It
rejects a dirty checkout in either report, two reports for the same
backend, missing observations and inconsistent revisions. To check a fresh
pair from a single clean source revision, keep the original reports and run

```sh
python -m tests.support.mounted_pair sqlite.json postgres.json
```

The output contains the SHA-256 of each complete canonical report for
independent retention. Size and timing are observations on this development
host. A small paired fixture supplies neither a soak result nor a sustainable
serving capacity.
