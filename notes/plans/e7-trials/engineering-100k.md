# E7 engine verification at 100,000 events

On 2026-12-12 the two SQLite builds and the two PostgreSQL builds produced
the same logical database manifest and the same exported files. Each backend
passed all nine operations. The baseline is built from seed 41 at `b3932ae0`.
These are feasibility measurements on a shared ten-core, 16 GiB arm64 Mac.
Other tests ran concurrently and the operating system cache was uncontrolled.
Statement 14 remains open.

The [SQLite report](engine-100k-41-sqlite.json) and
[PostgreSQL report](engine-100k-41-postgres.json) preserve each worker's
samples, configured limits, wall time, peak resident memory and the source
digests. The stricter report reader at `2d90a6c5` also accepted the original
observations, including the sequential export and verification intervals.

| Operation | SQLite | PostgreSQL |
|---|---:|---:|
| Full verification, seconds | 10.897 | 23.774 |
| Full verification worker peak, MiB | 112.9 | 115.4 |
| Checkpoint suffix, seconds | 3.926 | 8.790 |
| Suffix worker peak, MiB | 114.2 | 119.5 |
| Export write, seconds | 2.082 | 6.602 |
| Independent Python export verification, seconds | 0.794 | 1.726 |
| Independent TypeScript export verification, seconds | 3.142 | 7.507 |
| Ordinary purge, seconds | 3.124 | 4.458 |
| Purge including interruption and resumption, seconds | 2.598 | 10.110 |
| Deep queue read at offset 7,950, ms | 166.6 | 566.4 |
| Single-caller new decisions per second | 148.27 | 16.51 |

Times cover each operation's measured interval. Whole-worker elapsed time
also includes startup, checks and cleanup. The RSS figures are per fresh
verification process and exclude the database server. Direct PostgreSQL
used the pinned disposable container. These observations do not establish
relative database performance.

## Evidence at the cut

- All four builds had 50,000 decisions, 5,000 workflow links, 1,334 links
  across versions and 1,000 shadow decisions. The logical manifest SHA-256
  was `a227a5e251fca4c5103023a1c2234f2942b616e9ac3a3630756ce11b45144904`.
  The checkpoint covered 42,996 events. The separate tail covered the
  remaining 57,004. Only the full walk checked all 39,542 notes.
- Both export verifiers accepted 100,002 leaves across 64 streams. Each
  export contained 25,362,095 bytes. Its file manifest SHA-256 was
  `4e34642f49df52c394b95bbafef71a7de2fc93fd8e51c7375583b5ca69020a5d`.
- On each backend, separate fresh copies exercised an uninterrupted purge
  and a restart after 500 removed inputs. Each removed 10,000 inputs,
  5,170 notes, four written bodies and two expired request keys with six
  parts. Each subsequent verification covered 115,173 events, 34,372
  checked notes, 5,170 erased and zero unchecked. Both source-dependent
  cases remained in sealed storage and neither was application-readable.
- Each queue trial recorded 90 samples over 18 cells plus a deep read
  and verified 680 audit reads. Five samples per cell are insufficient
  to estimate a production p99. The largest cell maximum reached 1.63 s
  on SQLite and 0.64 s on PostgreSQL. The benchmark returned all 100
  replies without refusal, including 80 new decisions and 20 retries.

## SQLite queue follow-up

The [repeat at `edf2568a`](engine-100k-41-sqlite-queue.json) completed
all nine stages. The original and repeated SQLite trials agree on the
entire logical fixture and the independent export digest. The queue now
reads a bounded priority prefix and loads feedback for selected rows.
The [comparison test](../../../tests/test_bench_scale.py) checks every
cell's page size, all 680 audited reads and the deep offset of 7,950.

| Measurement | Original SQLite | Revised SQLite |
|---|---:|---:|
| Sum of 90 timed requests | 14.375 s | 4.036 s |
| Largest hot viewer time with an agent match | 1,629.34 ms | 13.31 ms |
| Deep read | 166.60 ms | 114.66 ms |

The slowest revised sample still took 955.81 ms for a small organization's
filtered viewer request. These shared-host samples do not establish a
latency bound. The [interrupted million-event result](engine-1m-41-sqlite-queue-failure.json)
remains a failed run and recorded no underlying exception. A subsequent
[isolated queue check](queue-recovery.md) verified the returned pages and
exposed slow reads for small and empty organizations.

## Why the database plan matters

On the [separate 10,000-event sample](plans-10000.json), explaining the
same 500 subjects with PostgreSQL showed a history scan for the ancestry
query and two for settlement at `e4408783`. Parameterized per-subject
lookups at `b3932ae0` used the existing index. Summed plan-node row
counts fell from 10,000 and 20,000 to 1,000 each. Shared buffer hits rose
from 626 and 1,252 to 1,661 each. No plan spilled. The SQLite sample
used the subject index without a temporary grouping tree. These are query
plan observations, separate from complete verification time.

## Reproduce

Follow the [isolated harness instructions](../e7-scale-harness.md) with
cached dependencies, a clean environment and the pinned database image.
Run the two backends separately. The driver creates and removes its own
storage. The following commands use the original guard limits.

```sh
for backend in sqlite postgres
do
  nice -n 12 uv run --frozen --offline python scripts/bench_scale.py \
    --profile engine --backend "$backend" --events 100000 --seed 41 \
    --rss-mib 2048 --scratch-mib 4096 --reserve-mib 16384 \
    --worker-seconds 7200
done
uv run --offline pytest -n0 tests/test_bench_scale.py tests/test_verification_plan.py
```

The fixture includes no recorded outcomes. The separate paging tests
exercise repeated and corrected outcomes. Pooled connections, simultaneous
callers, additional seeds, larger populations and sustained operation
remain separate checks. The signed records here use only synthetic data.
