# E3's trials (T1 to T9)

The trials of `notes/plans/e3-completion.md`, section 4, whose figures and what was decided
from them are in ADR-0038 ("Trials"). Throwaway scripts: none is imported by `src/` or `tests/`,
and none is linted. Each makes its own database on `mendari-pg-test` (`e3trials_<trial>_<hex>`)
and drops it, runs straight and through PgBouncer (`mendari-pgbouncer-test`, transaction mode),
and prints one JSON line a case, with the machine's load (1, 5 and 15 minutes) beside it.
`results/` holds the output of the runs the record quotes.

    uv run python notes/plans/e3-trials/t1_opening.py

| Script | Trial |
|---|---|
| `t1_opening.py` | T1, the opening as one pipeline. `--hosted --direct-url <direct> --pooler-url <pooled>` (ran on a Neon preview branch on 2026-12-08, all cases ok: `results/t1_hosted.jsonl`): TLS kept and no proxy, so one round trip is proven by time on each route (`straight`, `pooler`): per route, 40 rounds (`--samples`) of a lone `SELECT 1` and the opening with 1 to 6 reads; each opening's p50 must stay under 1.5 lone trips' p50 plus its own server time (`read - arrived`) plus 2 ms, where two trips would cost at least 2 lone trips plus that server time; a lone trip under 4 ms is `conclusive: false` and fails. Cases 2 to 5 as locally, case 5's window widened by the measured trip |
| `t2_count_guard.py` | T2, a count guard in plain SQL |
| `t3_write_kinds.py` | T3, updates and deletes in one `WITH`; the same-table sites; the guard |
| `t4_bytes_before_lock.py` | T4, bytes before the lock (`T4_UPLOADS`, 100) |
| `t5_row_security.py` | T5, forced row-level security with a non-owner role |
| `t6_hash_in_sql.py` | T6, the record hashed in SQL in one statement (`T6_SECONDS`, 8) |
| `t6_unprepared.py` | T6 again, as the engine runs it: T6's forms unprepared and a "full" form with what batch 2b's statement carries, in databases `rv2b_<hex>`; its argument `main`, `reps` or `holds`, `RV2B_PREPARE` (`none`, or prepared at 5). Output `t6u.jsonl`, `t6u_reps.jsonl`, `t6u_prepared.jsonl` |
| `t7_check_after_idle.py` | T7, the pool's check after idle; a write cut after its send. `--hosted` ran on a Neon preview branch on 2026-12-08, all cases ok (`results/t7_hosted.jsonl`) |
| `t8_sequencer.py` | T8, a sequencer against the lock (`T8_SECONDS`, 5) |
| `t9_hash_both_ways.py` | T9, 100,000 events hashed in Python and in SQL (`T9_EVENTS`) |
| `e4_keys_through_pooler.py` | E4's pooler trial (ADR-0037, "What only someone outside the code can do"; `notes/plans/e4-retry-contract.md`), by the store's own code in a database made the project's way (`AuditStore(..., migrate=True)`), straight and through the pooler: a key's reservation (its time in lone trips, reported) and 6 callers on one key, one holder; the fresh read, the reservation made to wait on another session's uncommitted insert of its key and then returning that session's committed row (or, rolled back, its own); the fenced commit, a claimant taken over by a second instance writing nothing chained (`ClaimFenced`) and the one that holds committing under the row's id; the writer fence of ADR-0028 (the rule raised under a running store: `WriterFenced`, nothing written). `--hosted --direct-url <direct> --pooler-url <pooled>`: ran on a Neon preview branch on 2026-12-08, all 25 cases ok (`results/e4_hosted.jsonl`) |

`common.py` holds what they share. `E3_DIRECT` and `E3_POOLED` override the two routes.
