# E7 development trial at 10,000 events

2026-12-12 · Mendari 0.5.1 · harness `ee26245b` on `ae2b4ae5`

Each run starts with exactly 10,000 committed rows in one chain. The engine and
registry run separately. The development trial exercises section 6 of
`git show 63397a78:notes/plans/e7-organization-data-and-scale.md`. It leaves
[engineering standard](../../../docs/engineering-standard.md) rows 10, 11
and 14 open. This shared machine and these samples cannot qualify a release.

## Application-level erasure guard

At `7f11755e`, seeds 41 and 4101 reproduced the same manifest per seed
on SQLite and Postgres, including an independent rebuild in each run.
[All four observations](denial-10000.json) verified 10,000 events, the
5,629-event checkpoint suffix and all 10,002 exported leaves in both
Python and TypeScript.

Each normal purge, and each purge resumed after 500 inputs, removed
1,000 inputs, 520 notes, four written items and two expired reservations.
The resulting 11,523 events verified in all eight cases. The application
could access **zero** expired improvement cases. An independent inspection
of the original encrypted dataset could still recover both cases with the
synthetic key. Removing these copies and verifying denial after restore
remain separate requirements. The results below predate the guard.

## Checkpoint fix and rerun

After `e07334e9`, the engine trials on `81c8c4c4` verified all 10,000
events and all 5,629 events after the checkpoint on both databases and
both seeds. See [the four rerun summaries](checkpoint-10000.json).
All four fixtures reproduced their original manifests on a second build.
Both export verifiers accepted all 10,002 leaves each time. The small
fixture now requires success with one leaf per page. The log tests still
require a refusal when the returning stream names a false predecessor.
In each trial both improvement cases remained readable after both purge
paths. The checkpoint fix has no effect on retention.

## Original findings

Eight runs covered two profiles, two backends and two seeds. All eight
full verifications passed. The 16 independently generated stores reproduced
the same logical data for each profile and seed. Both findings below
recurred in all four engine runs.

- **A genuine engine checkpoint tail fails.** Full verification including
  notes, recorded rows, stop order and the signed log succeeds. The signed
  checkpoint covers 4,371 events. The 5,629-event tail starts at leaf 4,373.
  Event 8,646 at leaf 8,647 is the first return of an organization whose
  previous leaf was 63. The first 4,096 leaves of the tail omit this stream.
  [The checkpoint walk](../../../src/mendari/core/log/tiles.py) initializes
  stream predecessors from just its first page. When this stream reappears,
  the walk expects zero and refuses it with `org_walk`. The CLI returns
  **exit 1** with `failed: ["tail"]` and preserves the other measurements.
  A failed tail has an attempted count and no verified count. All four
  registry runs exited successfully.
- **Two expired inputs remain readable in the improvement dataset.** The
  two cases match the original dataset digest after both sweeps. The source
  deletion events and full verification still hold. These are two additional
  copies, counted separately from the 1,000 expired source inputs. This
  trial looked at internal storage and makes no claim about exposure through
  a route.

A [small witness](../../../tests/test_bench_data.py) for the first finding
uses three legal hold events in organizations A, B, A, with a checkpoint
after the first. The default page size verifies the two-event tail.
With one leaf per page in the test, the full chain still verifies and
the tail refuses leaf three. The 10,000-event runs use the
unmodified page size. These observations describe the original build.

## Reproduce

From this checkout, use a shell without inherited deployment, credential,
Docker override or database settings. The runner creates a private scratch
directory, refuses existing files and accepts no target or reset argument.
The Postgres path requires a local Docker socket and a cached copy of the
[CI image](../../../tests/baselines/postgres.json). It creates a new
auto-removed container with a random password and one Docker-assigned
loopback port. It checks port ownership, server version and platform.
It never addresses the shared test server. The optional second export
check builds the pinned TypeScript verifier in scratch using Node 24 and
the local npm cache, with network downloads and install scripts disabled.

Repeat the two measurement commands serially with `backend` set to each of
`sqlite` and `postgres`, and `seed` set to each of `41` and `4101`. Keep the
engine's stdout even on the reported tail failure. `--events 200` selects
the small test recipe. The CLI rejects other sizes.

```sh
backend=sqlite
seed=41
nice -n 10 uv run --frozen --offline python scripts/bench_data.py --backend "$backend" --profile engine --events 10000 --seed "$seed" --typescript
nice -n 10 uv run --frozen --offline python scripts/bench_data.py --backend "$backend" --profile registry --events 10000 --seed "$seed"

uv run --frozen --offline pytest -n0 tests/test_bench_data.py -k tail_keeps
nice -n 10 uv run --frozen --offline pytest -n0 tests/test_bench_data.py tests/test_bench_chain.py tests/test_spdx.py tests/test_vocabulary.py tests/test_engineering_standard.py --durations=5
coverage_dir=$(mktemp -d)
COVERAGE_FILE="$coverage_dir/.coverage" nice -n 10 uv run --frozen --offline coverage run -m pytest -n0 tests/test_bench_data.py --durations=3
RAYON_NUM_THREADS=1 nice -n 15 uv run --frozen --offline ruff check src tests scripts
RAYON_NUM_THREADS=1 nice -n 15 uv run --frozen --offline ruff format --check src tests scripts
nice -n 15 uv run --frozen --offline mypy src tests
uv run --frozen --offline mypy scripts/bench_data.py tests/support/bench_data*.py tests/test_bench_data.py
uv run --frozen --offline python scripts/check_dco.py --base ae2b4ae5 --head HEAD
```

The focused suite passed 989 checks including the new harness tests.
All 38 harness tests also passed under subprocess coverage with the
coverage data in a disposable directory.
Ruff passed the repository checks and format check. Both mypy commands
passed. This was a targeted development check. The full test, compatibility,
browser and release suites were outside the trial.

The [command](../../../scripts/bench_data.py) emits a single JSON object
of at most 64 KiB. The largest of the eight was 18,594 bytes. The format
`mendari-bench-data/1` contains the versioned recipe, code and input
hashes, per-table counts, event mix, checkpoint, chain head,
rebuild digest, wall times, peak RSS, measured HTTP latencies, failures
and observations. No input, draft, note, secret, service URL or
database is included. `tests.support.bench_data.validate_report` rejects
missing samples, changed digests, wrong populations and incomplete jobs.

## Fixture and timing contract

- The [runner](../../../tests/support/bench_data.py) builds two fresh
  stores from the same seed, verifies each and requires identical manifests.
  The [fixture](../../../tests/support/bench_data_fixture.py) hashes each
  row with its column names and values, hashing binary values separately,
  and sorts row hashes within a table. No database page or scan order
  enters this digest. It counts chain rows directly. The bridge and one
  key introduction bring each signed log to 10,002 leaves.
- UTC starts at `2026-01-01T12:00:00Z`. The isolated generator controls
  timestamps, ids, test-only nonces, credentials, signing keys and draw
  order. Input copies are read one at a time because the order of audited
  reads in a multi-row query can differ between databases. The reservation
  writer and sweep use the simulated epoch for their SQL clock expression.
  Elapsed times always use the real monotonic performance counter.
- Every trial gets a new interpreter and a private copy of the verified
  quiescent cut. SQLite uses a closed, checkpointed file. Postgres clones
  the database with `createdb -T`. The runner verifies the starting count
  and head before measuring. It times database preparation separately.
  RSS comes from OS high-water counters, including native allocations.
  The HTTP worker contains the caller, application and, for decisions, the
  local provider on separate threads. The verifier in Node has its own
  counter. Database server memory is outside these numbers.
- The [engine](../../../tests/support/bench_data_engine.py) creates 64
  organizations. Of 5,000 decisions, 4,000 belong to the hot owner, 500 to
  the second and 500 to 61 others. The smallest has two. One is empty. The
  mix is 2,500 AUTO, 1,500 HUMAN_REVIEW, 500 ABSTAIN and 500 BLOCK. Exactly
  1,000 remain pending and 1,000 were resolved. Of 500 links, 134 cross
  versions of the routing agent (1.0.0 and 1.1.0). Two other agents run at
  1.0.0, including one with a level-two approval. The 100 shadow decisions
  run in separate pairs. A deployment hold and an organization hold each
  cover a decision. There are 834 proposals, 250 starts with receipts,
  417 held drafts, 250 withheld drafts, 1,633 feedback events, one
  evaluation job, one dataset and one written round.
  The 4,750 typical inputs are 1 KiB, 245 are 8 KiB and five are 64 KiB,
  measured as canonical input JSON. A key rotation reseals the 5,000
  inputs, 2,585 notes, the dataset and four written items in 40 batches.
  Follow-up ratings complete the cut, one legal event at a time. Two stale
  multipart reservations are taken over and expire together. A third
  reservation remains live.
- The [registry](../../../tests/support/bench_data_registry.py) has
  64 claims, 32 approved, 16 pending and 16 refused. Each namespace signs
  four distinct archives with common member files. Versions 1.0.0 and
  1.3.0 remain active within their namespaces, 1.1.0 was recalled and
  1.2.0 was deleted. Only approved namespaces are publicly listed. The 128
  verified sites submit 256 signed reports including 128 corrections.
  Two signed publisher evaluations leave one live and one superseded.
  Token issuance, revocation, reviews and ticket withdrawals advance the
  history within their caps. The registry regression subprocess is disabled,
  as in the deterministic registry-row fixture.

## Measurements

One run per cell on Darwin 24.6.0, arm64, 10 logical CPUs, 16 GiB RAM,
APFS, Python 3.12.12, SQLite 3.50.4, Node 24.22.1 and direct PostgreSQL
16.16 on Docker Desktop. PG below means Postgres. One-minute host load
samples ranged from 11.3 to 68.5. The OS cache was uncontrolled.
No additional indexes, statistics collection or cache preparation were
requested. Standard schema and index creation are part of opening a fresh
store. These are observations on a shared host, with no paired candidate,
regression verdict or extrapolation.

Each build time includes creation, seeding, signing, validation and logical
hashing inside its worker. Integration shows the first build's cold signer
separately. Verification includes checking a signed statement kept outside
the measured clone. Its RSS is the high-water mark of that fresh worker,
including imports and opening the store. Each full verification counted
exactly 10,000 events. Each engine run checked all 3,884 notes and found no
stop-order violations.

| Store | Run | Build s | Rebuild s | Integrate ms | Verify ms | Verify MiB | DB MiB | Index MiB |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| engine | SQLite 41 | 10.50 | 9.89 | 186.7 | 613.7 | 154.2 | 35.5 | 5.3 |
| engine | SQLite 4101 | 10.43 | 11.02 | 208.2 | 776.7 | 154.1 | 35.5 | 5.3 |
| engine | PG 41 | 113.70 | 133.70 | 875.2 | 1202.7 | 162.4 | 50.0 | 8.7 |
| engine | PG 4101 | 97.21 | 154.95 | 851.6 | 1462.3 | 169.0 | 50.1 | 8.6 |
| registry | SQLite 41 | 15.75 | 15.48 | 269.3 | 278.3 | 120.0 | 14.2 | 2.6 |
| registry | SQLite 4101 | 22.77 | 22.17 | 540.9 | 309.5 | 116.0 | 14.3 | 2.6 |
| registry | PG 41 | 135.36 | 82.25 | 568.2 | 724.7 | 127.9 | 25.5 | 5.6 |
| registry | PG 4101 | 165.71 | 285.45 | 956.9 | 1277.5 | 114.7 | 25.4 | 5.6 |

Database size is the SQLite page count times page size, or
`pg_database_size` including its system catalogs. Index bytes are included.
SQLite WAL size is a separate snapshot in the JSON. Clone preparation and
total worker time including startup are `prepare_database_ms` and `wall_ms`.

### Engine checkpoint and export

The tail column times the refusal. Each verifier accepted 10,002 leaves
in 64 streams, using the synthetic public root derived outside the store.
Python times the verifier call and Node includes interpreter startup. The
export write and optional offline TypeScript build are timed separately.

| Run | Failed tail ms | Write ms | Python ms | Python MiB | Node ms | Node MiB |
| --- | --- | --- | --- | --- | --- | --- |
| SQLite 41 | 301.5 | 316.2 | 76.4 | 98.1 | 366.5 | 99.9 |
| SQLite 4101 | 406.2 | 397.9 | 147.7 | 99.6 | 972.1 | 105.9 |
| PG 41 | 900.3 | 744.9 | 111.4 | 105.2 | 1085.4 | 88.6 |
| PG 4101 | 858.9 | 803.8 | 178.8 | 103.6 | 2085.5 | 87.1 |

### Retention

The 30-day sweep on every engine copy removed 1,000 source inputs, 520
notes, four written bodies and two expired reservations with six parts.
It preserved exactly 4,000 input IDs, every expected live note, and a live
reservation with three parts. The input batches held 500 each and the
note batches held 500 and 20. The empty sweep recorded its own summary.
Both the uninterrupted and resumed histories verified at 11,523 events.
Resume injects an exception just after the first 500-input transaction
commits, then calls the sweep again on that copy. It tests re-entry within
one process. RSS is the worker peak through the first sweep, before checking
the residuals. Log catch-up and final verification are timed outside it.

| Run | Sweep ms | First / last input ms | Held ms | Empty ms | Resume ms | Sweep MiB | Verify after ms |
| --- | --- | --- | --- | --- | --- | --- | --- |
| SQLite 41 | 149.9 | 32.1 / 64.5 | 146.8 | 1.8 | 105.1 | 88.9 | 642.2 |
| SQLite 4101 | 202.7 | 44.4 / 77.7 | 200.0 | 1.2 | 174.4 | 88.9 | 796.0 |
| PG 41 | 152.7 | 51.0 / 34.4 | 109.5 | 12.3 | 204.2 | 98.5 | 987.5 |
| PG 4101 | 358.7 | 108.7 / 45.2 | 283.4 | 34.5 | 304.8 | 94.3 | 1145.9 |

Registry cleanup models one publisher stopping between its archive write
and version submission. The trial adds that one signed orphan to a clone
after measuring the starting cut. Dry run and removal name exactly the same
hash. All 192 retained archives survive. No new chain events are required.

| Run | One orphan ms | Empty scan ms | Verify after ms |
| --- | --- | --- | --- |
| SQLite 41 | 0.9 | 0.4 | 284.1 |
| SQLite 4101 | 1.0 | 0.4 | 336.6 |
| PG 41 | 10.3 | 2.6 | 495.5 |
| PG 4101 | 37.1 | 16.9 | 967.6 |

### Queue over HTTP

The [HTTP worker](../../../tests/support/bench_data_http.py) sends five
requests per cell to `GET /api/review?limit=50`, 90 per run. A synthetic
reviewer sees decrypted inputs. A viewer sees metadata. Returned IDs,
ordering through timestamp ties, feedback, action ids, held drafts,
followers and input disclosure are checked against a generation-time
witness. A hit returns 50 records for the hot owner and two for the
small one. Misses return none. Each run added 520 audited reads and verified 10,520
events after log catch-up. Additional checks cover the default limit of 100, a request
for 501 capped at 500, the summary, and a store query at offset 750.

Cells show nearest-rank p50 / p99 in milliseconds. With five replies p99
is simply the maximum. The `many` filter selects the primary agent.
The four runs together covered 360 measured replies and 2,080 audited reads.
Sessions use synthetic claims with notice acknowledgement disabled. No
identity provider or external service participates.

| Owner / role / filter | SQLite 41 | SQLite 4101 | PG 41 | PG 4101 |
| --- | --- | --- | --- | --- |
| hot / viewer / all | 14.21 / 29.01 | 15.12 / 34.49 | 55.93 / 101.41 | 137.49 / 211.92 |
| hot / viewer / many | 14.09 / 18.99 | 14.69 / 17.83 | 57.02 / 73.06 | 63.57 / 91.73 |
| hot / viewer / missing | 2.45 / 5.22 | 2.81 / 3.31 | 16.33 / 23.87 | 12.88 / 15.43 |
| hot / reviewer / all | 16.82 / 24.76 | 32.42 / 46.35 | 64.18 / 69.37 | 78.94 / 120.09 |
| hot / reviewer / many | 21.27 / 34.36 | 36.99 / 50.67 | 52.27 / 68.91 | 43.15 / 99.66 |
| hot / reviewer / missing | 1.59 / 1.81 | 5.32 / 5.75 | 12.01 / 21.99 | 16.07 / 32.61 |
| small / viewer / all | 5.39 / 6.69 | 14.86 / 29.38 | 20.74 / 29.88 | 31.24 / 45.15 |
| small / viewer / many | 8.40 / 15.49 | 11.96 / 15.62 | 30.70 / 36.65 | 41.24 / 53.34 |
| small / viewer / missing | 1.83 / 2.48 | 3.96 / 4.83 | 14.30 / 26.04 | 12.75 / 14.48 |
| small / reviewer / all | 4.95 / 5.26 | 6.09 / 12.40 | 39.02 / 47.36 | 28.71 / 39.49 |
| small / reviewer / many | 7.90 / 11.79 | 9.38 / 10.36 | 34.27 / 49.45 | 39.54 / 40.94 |
| small / reviewer / missing | 3.04 / 4.38 | 3.83 / 4.44 | 12.91 / 19.14 | 12.93 / 20.36 |
| empty / viewer / all | 2.43 / 5.19 | 5.48 / 7.71 | 18.72 / 33.42 | 15.70 / 18.24 |
| empty / viewer / many | 5.18 / 5.49 | 9.43 / 12.36 | 21.86 / 37.10 | 11.57 / 18.34 |
| empty / viewer / missing | 1.40 / 1.57 | 3.48 / 3.58 | 26.46 / 32.21 | 11.37 / 15.00 |
| empty / reviewer / all | 2.19 / 2.65 | 6.26 / 7.06 | 22.57 / 29.65 | 27.68 / 30.67 |
| empty / reviewer / many | 5.14 / 7.16 | 9.59 / 15.43 | 19.78 / 22.24 | 11.75 / 13.61 |
| empty / reviewer / missing | 1.43 / 1.51 | 3.71 / 6.29 | 40.68 / 68.47 | 12.15 / 14.42 |

### Populated decision benchmark

One signed-in service key, one caller, one engine and a metered synthetic
agent on loopback HTTP. No added delay. The service returns the same refill
decision as `scripts/bench_chain.py`. The large request has a 5,000-character
body. Six warmups precede 20 cycles of five requests. All 100 measured
requests per run were admitted and completed. Across the four runs,
320 requests created decisions and 80 replayed. None was refused.
The unique IDs and priced ledger counts include the warmups. Post-write
verification covered 10,174 events. Rates exclude warmups. Latencies are
p50 / p99 in milliseconds. With 20 replies per cell, p99 is the maximum.

| Request | SQLite 41 | SQLite 4101 | PG 41 | PG 4101 |
| --- | --- | --- | --- | --- |
| unkeyed | 3.94 / 13.85 | 7.98 / 25.28 | 45.11 / 136.92 | 38.13 / 133.86 |
| keyed | 4.25 / 12.55 | 10.72 / 20.99 | 63.19 / 189.28 | 46.59 / 114.27 |
| replay | 1.48 / 4.88 | 3.55 / 5.47 | 30.95 / 77.07 | 24.80 / 58.71 |
| linked | 4.29 / 10.24 | 10.04 / 17.17 | 48.68 / 137.07 | 37.91 / 77.00 |
| heavy | 4.11 / 7.10 | 8.44 / 30.50 | 54.75 / 120.47 | 32.94 / 65.81 |

| Run | Replies/s | New decisions/s | HTTP MiB | Queue MiB | Deep query ms |
| --- | --- | --- | --- | --- | --- |
| SQLite 41 | 232.4 | 185.9 | 107.7 | 129.2 | 14.6 |
| SQLite 4101 | 109.9 | 87.9 | 107.2 | 124.0 | 20.0 |
| PG 41 | 16.8 | 13.4 | 104.1 | 119.6 | 24.9 |
| PG 4101 | 23.9 | 19.2 | 103.9 | 105.6 | 33.3 |

HTTP memory is the worker peak through serving and checking the replies,
before post-run log integration and verification. For Postgres the
existing round-trip counter also records the following totals over the
100 timed decision requests. Its client-side lock wait includes the
opening round trip.

| Run | Trips | Locks | Max statements under lock | Pool wait ms | Lock wait ms | Held ms |
| --- | --- | --- | --- | --- | --- | --- |
| PG 41 | 2068 | 80 | 1 | 64.9 | 240.9 | 679.8 |
| PG 4101 | 2060 | 80 | 1 | 46.8 | 170.0 | 513.2 |

## Reproducibility

Both builds of each logical fixture and both backends produced identical
manifest hashes and chain heads for each seed. The engine export directory
digests also matched across backends. The two different seeds produced
different hashes. Each registry cut includes 1,594 tickets, of which 256
were reported, 1,210 withdrawn and 128 still stored as open but expired.
The 256 signed archives together expanded to 7,864,320 tar bytes. The
compressed totals were 977,299 and 977,320 bytes for seeds 41 and 4101.
The engine cut was 2026-02-01 12:08:20 UTC and the registry cut was
2026-02-19 12:31:00 UTC on the simulated clock.

| Profile / seed | SHA-256 of manifest | Chain head |
| --- | --- | --- |
| engine 41 | `b5db8ba8743e45521bae69b4b0022d9c1b6a072d304e62c85557ccf13709d8e5` | `273bfce5e79c52d03859018a2a0ba8f2863842078c1ba068a85e9da4c4961cc3` |
| engine 4101 | `81f4cd4c81fa93a5e3b451ca521a654429ff87f35af1afce445881e0f52fd59b` | `70043a6ec696fed59ccdf7a417b08514210c8527830b5e10a84186e09f57c18a` |
| registry 41 | `7179f0d3891b42f54e7834f61fb3c5290e3030a155d318c6731d5682bcffab75` | `afd2b3fbea00427a5da3ab5c6be03465189b413553ccca3a8d44683ee1258f3f` |
| registry 4101 | `fc5317192631dcab56883d3c1426090d9b76944497ffea65e77f2608d75e9ceb` | `627e27ad39e40f944f01ee265230d666a5fbd3a70d7b76a2573820751249a40f` |

The table below binds the run to the files the harness hashed. The exact
digest selections are in `sources()`. The PostgreSQL image digest is the
multi-architecture index from the CI pin.

| Input | SHA-256 |
| --- | --- |
| engine_sha256 | `e1a7adc7040e5a7d07a99f444e3dc3c2b1ff5f673d18a776b50bfcec5684ad3a` |
| harness_sha256 | `e70520787f4810f5a4cb33f6caaad1765178cf85ff54f314703579d51d430bc9` |
| agents_sha256 | `81686ff2d60dd5beb5a03161f8bcee697f3fa5938a945851b0af8ba2731793ca` |
| typescript_sha256 | `a1adef01407bdfea745fe5f9c61f4f6afcc988c667a0915687d03543b625edc4` |
| dependencies_sha256 | `25b49848afc86720a3adf7682ce0fae65ab371a03da5dcafb568dfd1db7daa83` |
| Postgres | `f2f98726820d0342055351c6e9d36e705f5bfffb3dd53ff556325114b08afb6d` |

The engine export directory SHA-256 values were
`312c4ec651535af88970af46aeefbaa0d9e45a0bee97bee1eb9addf44cbea8bb`
for seed 41 and
`994dd88deed4b8121aec2315f4f5583b5641aed0b9f5b26e9dc27f5b10c8699a`
for seed 4101. These are hashes of the sorted relative filename to
file-digest mappings.

<details>
<summary>Machine-readable observations for all eight runs</summary>

One JSON object per run, with exact timings and counts selected from the
CLI output. These are subsets of the full reports. The CLI emits the
complete objects with all latency samples.

```jsonl
{"backend":"sqlite","profile":"engine","seed":41,"events":10000,"taken_utc":"2026-12-12T08:33:35+00:00","qualifying":false,"failed":["tail"],"fixture_sha256":"b5db8ba8743e45521bae69b4b0022d9c1b6a072d304e62c85557ccf13709d8e5","verify_ms":613.655,"verify_peak_rss_bytes":161677312,"purge_ms":149.906167,"purge_removed":{"idempotency_keys":2,"inputs":1000,"notes":520,"written":4},"verified_after_purge":11523,"remaining_copies":2,"resumed_ms":105.066875,"tail_failure":{"code":"org_walk","first_tail_leaf":4373,"leaf":8647,"page_size":4096,"previous_leaf":63,"reason":"log","sequence":8646},"verified_leaves":10002,"python_export_verify_ms":76.43425,"node_export_verify_ms":366.543917,"audited_reads":520,"decision_replies":100,"new_decisions":80,"decisions_per_s":185.94082070331663}
{"backend":"sqlite","profile":"engine","seed":4101,"events":10000,"taken_utc":"2026-12-12T08:34:53+00:00","qualifying":false,"failed":["tail"],"fixture_sha256":"81f4cd4c81fa93a5e3b451ca521a654429ff87f35af1afce445881e0f52fd59b","verify_ms":776.659291,"verify_peak_rss_bytes":161611776,"purge_ms":202.669042,"purge_removed":{"idempotency_keys":2,"inputs":1000,"notes":520,"written":4},"verified_after_purge":11523,"remaining_copies":2,"resumed_ms":174.3815,"tail_failure":{"code":"org_walk","first_tail_leaf":4373,"leaf":8647,"page_size":4096,"previous_leaf":63,"reason":"log","sequence":8646},"verified_leaves":10002,"python_export_verify_ms":147.6535,"node_export_verify_ms":972.100041,"audited_reads":520,"decision_replies":100,"new_decisions":80,"decisions_per_s":87.92957314252388}
{"backend":"sqlite","profile":"registry","seed":41,"events":10000,"taken_utc":"2026-12-12T08:34:18+00:00","qualifying":false,"failed":[],"fixture_sha256":"7179f0d3891b42f54e7834f61fb3c5290e3030a155d318c6731d5682bcffab75","verify_ms":278.303291,"verify_peak_rss_bytes":125796352,"purge_ms":0.949166,"purge_removed":{"orphan_archives":1},"verified_after_purge":10000}
{"backend":"sqlite","profile":"registry","seed":4101,"events":10000,"taken_utc":"2026-12-12T08:35:34+00:00","qualifying":false,"failed":[],"fixture_sha256":"fc5317192631dcab56883d3c1426090d9b76944497ffea65e77f2608d75e9ceb","verify_ms":309.548042,"verify_peak_rss_bytes":121585664,"purge_ms":0.979458,"purge_removed":{"orphan_archives":1},"verified_after_purge":10000}
{"backend":"postgres","profile":"engine","seed":41,"events":10000,"taken_utc":"2026-12-12T08:36:28+00:00","qualifying":false,"failed":["tail"],"fixture_sha256":"b5db8ba8743e45521bae69b4b0022d9c1b6a072d304e62c85557ccf13709d8e5","verify_ms":1202.688959,"verify_peak_rss_bytes":170295296,"purge_ms":152.6685,"purge_removed":{"idempotency_keys":2,"inputs":1000,"notes":520,"written":4},"verified_after_purge":11523,"remaining_copies":2,"resumed_ms":204.232875,"tail_failure":{"code":"org_walk","first_tail_leaf":4373,"leaf":8647,"page_size":4096,"previous_leaf":63,"reason":"log","sequence":8646},"verified_leaves":10002,"python_export_verify_ms":111.374084,"node_export_verify_ms":1085.403334,"audited_reads":520,"decision_replies":100,"new_decisions":80,"decisions_per_s":13.442101497821865}
{"backend":"postgres","profile":"engine","seed":4101,"events":10000,"taken_utc":"2026-12-12T08:45:14+00:00","qualifying":false,"failed":["tail"],"fixture_sha256":"81f4cd4c81fa93a5e3b451ca521a654429ff87f35af1afce445881e0f52fd59b","verify_ms":1462.346875,"verify_peak_rss_bytes":177258496,"purge_ms":358.745166,"purge_removed":{"idempotency_keys":2,"inputs":1000,"notes":520,"written":4},"verified_after_purge":11523,"remaining_copies":2,"resumed_ms":304.847708,"tail_failure":{"code":"org_walk","first_tail_leaf":4373,"leaf":8647,"page_size":4096,"previous_leaf":63,"reason":"log","sequence":8646},"verified_leaves":10002,"python_export_verify_ms":178.769375,"node_export_verify_ms":2085.536959,"audited_reads":520,"decision_replies":100,"new_decisions":80,"decisions_per_s":19.15576818192185}
{"backend":"postgres","profile":"registry","seed":41,"events":10000,"taken_utc":"2026-12-12T08:41:26+00:00","qualifying":false,"failed":[],"fixture_sha256":"7179f0d3891b42f54e7834f61fb3c5290e3030a155d318c6731d5682bcffab75","verify_ms":724.656459,"verify_peak_rss_bytes":134103040,"purge_ms":10.287,"purge_removed":{"orphan_archives":1},"verified_after_purge":10000}
{"backend":"postgres","profile":"registry","seed":4101,"events":10000,"taken_utc":"2026-12-12T08:50:21+00:00","qualifying":false,"failed":[],"fixture_sha256":"fc5317192631dcab56883d3c1426090d9b76944497ffea65e77f2608d75e9ceb","verify_ms":1277.499,"verify_peak_rss_bytes":120225792,"purge_ms":37.084875,"purge_removed":{"orphan_archives":1},"verified_after_purge":10000}
```

</details>

## Work still open

The page-boundary failure and the surviving improvement copies require
separate product changes. The trial does not cover mixed mounted stores,
4,096 streams, pooled requests, added network delays, multiple callers
or processes, load isolation, an external signer or key manager, key
service failure, actual process death or recovery under concurrent writes.
Index candidates, query-plan and spill analysis, large fan-out cases,
database and pooler peak memory, aggregate process-tree limits, full
WAL and I/O accounting, preflight capacity and runner qualification remain
open. No million-event, paired-regression, steady-load or soak claim follows
from these development runs.
