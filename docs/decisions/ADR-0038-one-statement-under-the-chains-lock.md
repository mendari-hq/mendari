# ADR-0038: One statement under the chain's lock, everywhere

## Status

Accepted, 2026-12-08, with the figures of its trials, for what the plan and its review
approved. **D1's batch 2b** was then designed, reviewed in two lenses (approved with
corrections, twelve findings, each resolved: the plan's section 5 and its "Review") and measured
again as the engine would run it ("T6 again"); on those figures it is **parked behind ADR-0033
point 5's trigger**, and the record keeps stage 1's form until that trigger fires (D1). The owner
approved the design and its parking on 2026-12-08; nothing of it is built until the trigger fires.
Written the same day from wave E3's
completion plan (`notes/plans/e3-completion.md`, approved after an independent design review in
three lenses, 33 findings kept, and a re-check that opened findings A to H, each resolved: its
"Review"), and Proposed until its trials were in. The trials, T1 to T9 of the plan's section 4,
were then run on `mendari-pg-test`, straight and through `mendari-pgbouncer-test` in transaction
mode, each with the machine's load beside it (1, 5 and 15 minutes; the machine is shared and was
loaded). Their scripts are kept, throwaway, with the plan (`notes/plans/e3-trials/`, their raw
output in `results/`); "Trials" below gives what each found and what was decided from it. D1,
which the plan left to the trials, is decided from T6, T8 and T9 alone. T7's part through the
hosted pooler (Neon, its compute suspended) is the owner's: its script is written
(`t7_check_after_idle.py --hosted`) and has not been run against any hosted database.

It finishes wave E3 of `notes/engineering.md` past what ADR-0033's stage 1 built, beside two
records it builds on and does not repeat: ADR-0036 (counters on a pool of their own, accepted),
whose scope it amends by name (point 5 below), and ADR-0037 (the retry contract, wave E4),
whose mechanisms for the stops and the key's reservation it adopts, in the order of point 9.
ADR-0037 names this record in turn.

Nothing is built by this record: no code in `src/`. Every batch it plans keeps four invariants:
no decision changes (the demo agent stays at 326 of 600 automated; `core/policy.py`,
`core/spec.py` and `core/workflow_runs.py` are not edited); no table, event kind or payload key
changes under the marks current at each batch, so every batch can be taken back to the release
before it without a restore; releases that share a database keep excluding each other (point 5,
"Rollout"); and every row stays byte for byte what today's path writes for the same head and
time, held by a property test per converted site against today's code kept in the tests.

## Context

What the plan measured (its section 1), in short. The lock ratchet
(`tests/baselines/lock_ratchet.json`) holds 101 exclusive sites, 98 of them over one statement
under the chain's lock, up to 67 (`_Rotation._apply_inputs`). A run of the whole suite on Postgres
with an instrument beside the code (`notes/plans/e3-shapes/`) recorded what each site runs under
the lock: reads dominate; 56 of the 99 sites that are not opens update or delete; 20 make more
than one chain insert; 12 chain nothing and use the lock as a mutex; eight write one table with
two verbs. Read from the code: no foreign keys, and every id a payload names made in Python;
`usage_ledger` written under the lock and outside it on the same rows, so one organization's
stalled counter can hold every organization's chained writes up to the lock's bound (ADR-0036's
correction (a)); bytes under the lock (a version's files up to `MENDARI_STORE_MAX_ARCHIVE_BYTES`,
32 MiB by default, about 2.7 s on the wire at 100 Mbit/s); scans under the lock that grow with
the deployment's data; the registry hashing rows as read back; each store's open taking the lock.

Statement 4 of `docs/engineering-standard.md` is the target, with statement 5's parts that E3
owns (overload, one organization against another, connections).

## Decision

The design is the plan's section 2, which this record adopts as written and does not repeat; the
points below name each part, and say where a trial changed it.

1. **One shape for every exclusive session** (plan 2.1). The opening is one round trip: `BEGIN`
   and its bounds, `arrived` (`clock_timestamp()`), the advisory lock, `granted` with `xid` and
   `pid`, the site's own reads with parameters, and `read`, as one pipeline with one Sync. Under
   the lock, Python only. The write is one data-modifying `WITH` and `COMMIT` in one round trip.
   Every opening read is keyed and bounded; a read that scans moves before the lock as a hint.
   Statements under the lock: 1. Round trips held: 1. T1 holds the opening as one round trip.
2. **The write takes four kinds** (plan 2.2): `Insert`, `Update`, `Delete`, each with the row
   count Python expects, and at most one guard write. The counts guard the commit in plain SQL,
   no function: T2's form (point 2 of "Trials"). The rule "a table at most once a write" is kept
   and narrowed by T3: two writes of one table are admitted only where every update or delete
   among them names its rows by key, and no insert of the list makes a row it names; a key
   replaced is one upsert. Six of the plan's eight same-table sites (section 1.2) are of that
   kind and agree on both databases. The other two, `request_ticket` and `withdraw_ticket`, are
   same-table only through the nonces' housekeeping, `DELETE FROM hub_site_nonces WHERE
   created_at < ?`, a predicate, not a key: T3's case agreed only because the inserted nonce's
   time falls after the cutoff, and its trap case shows a predicate write over an inserted row
   diverging between the two databases. They are admitted because the plan's section 2.5 moves
   that delete out of the request into an unchained statement of its own, which leaves their
   write one insert of the table; a delete by a predicate beside an insert of its table is
   refused when the list is built.
   **What a count that differs means.** A write is one of three: unconditioned, held at its
   expected count; conditioned on the guard (ADR-0037's fence), at its count or 0, all of them
   together, 0 with the guard short being the fenced answer, which commits the writes the guard
   does not condition (the plan's section 2.2); or conditioned on a refusal's predicate (a
   covering stop, ADR-0037 section 1 point 4; the PHI facts, D1), at its count or 0, all of
   them together. All 0 under a predicate is a refusal, not a divergence: the main query casts,
   through one `CASE` in stage 1's order, a text with its own prefix naming the fact,
   `('mendari.refused:stop:<ids>')::int` (`undecided`, `phi`, `retired`, `head_time`, `stop`, in
   that order, read from the predicates' own values in the same query), so it raises `22P02`
   before `COMMIT` and nothing is kept, as stage 1's `ROLLBACK` keeps nothing on the same
   refusal. The text names no value a request supplied; it carries the typed ids the store made
   itself that the client needs to answer as stage 1 does (the hold in force, the registry
   approval as 0 or 1, the risk approval in force, the head's seq, the protection mode), each
   held to its form in SQL first, as `literal()` holds the opening's (batch 2b's design review,
   I-2). The client tells `mendari.refused:` from `mendari.diverged:` by prefix: a stop is
   ADR-0037's look-up of the decision's own earlier commit, then `StopsMoved` with those ids and
   the capped rebuild; `phi` and `retired` the errors stage 1 raises for them; `head_time` is
   `ChainHeadUnreadable` naming the seq (D1); `undecided` is one try in stage 1's form (D1). The
   input hash key's epoch is not a refusal: its mark is conditional chain content (D1). Any
   other mix of counts, a predicate's writes partly 0 among them, is `ChainWriteDiverged` (a
   500). An `Update` names its values list's columns `column1`, `column2`
   ...: the alias form `AS v(id, ...)` is a syntax error on SQLite (T3).
3. **Rows whose effect a payload names are locked in the opening** (plan 2.3), `FOR UPDATE
   NOWAIT`, so the write needs no compare-and-set on old values.
4. **Rows read back to be hashed are projected in Python** (plan 2.4), held by a parity test per
   row kind on both databases before batch 6 relies on it; a kind it cannot hold keeps today's
   read-back as a named exemption of two statements.
5. **Sessions that chain nothing leave the lock, over two releases** (plan 2.5): ten of the twelve
   (`purge` and `capability_since` stay exclusive), on `Backend.unchained()`, one `BEGIN
   IMMEDIATE` on SQLite and one transaction on a fourth pool, `unchained`
   (`MENDARI_DB_UNCHAINED`, default 2, `min_size` 0), on Postgres. This amends ADR-0036's scope
   by name: `counters` stays for one-row counters. ADR-0037's reservation, takeover and release
   take `counters`. The connection budget becomes readers + writers + counters + unchained,
   4 + 2 + 2 + 2 = 10 a store at most, 20 with the registry, times the instances. Release N adds
   the row locks and predicates and keeps the lock, every new row lock under it `NOWAIT`;
   release N+1 drops the lock; an install skips no release across N to N+1 while it serves.
6. **Bytes before the lock** (plan 2.6): a content-addressed blob (`store_files`, `hub_archives`)
   is written before the exclusive session in an unchained transaction, after the store's
   quotas, existence and PHI checks on a reader; the opening reads which of its hashes are
   present and retries once where a purge removed one. A refused publish removes its own archive
   under the registry's lock with `delete()`'s predicate; `purge-archives` is exclusive. The byte
   quota is exact up to an organization's own uploads in flight: it can be passed by at most
   (k − 1) × `MENDARI_STORE_MAX_ARCHIVE_BYTES`, k that organization's upload requests between
   the reader's check and the version's commit, limited by the server's concurrency
   (`MENDARI_THREADS`, 40 a process, times the processes or instances) and narrowed by
   `MAX_PENDING_UPLOADS` and the daily `store_uploads` quota where set: about 1.2 GiB at the
   install's defaults. Stated, in `docs/` beside `MENDARI_STORE_ORG_BYTES` too, and the exact form
   (a running total, a table and a mark) left to the first release that raises the engine's mark
   for another reason. T4 holds the design; its figures are in "Trials".
7. **No wait under the lock (invariant W)** (plan 2.7): once the chain's lock is granted, no
   statement waits for a lock that a session without it holds. An inventory built from the source
   (`tests/test_lock_tables.py`, by `ast`, transitively) lists every table written both under the
   lock and outside it with how W holds: (a) disjoint rows, (b) `FOR UPDATE NOWAIT` in the
   opening, (c) no longer written, (d) every write outside the lock sent with its `COMMIT` in one
   round trip, so a wait under the lock is at most the row's writers in flight times the
   statement bound, never a client's stall.
8. **Exemptions are named and bounded** (plan 2.8): `LOCK_EXEMPTIONS` in `core/db.py`, read by
   the ratchet and by the `Write` list at run time: a schema's DDL at a named step; a row kind
   whose projection cannot be held equal; a same-table site T3 could not admit (none, by T3);
   and in bytes only, the record (`max_body_bytes()` × the sealing's expansion, plus the notes'
   bound), `add_dataset` and `create_round`. An open of a current schema is held to 0.
9. **Room for E4, and the order with ADR-0037** (plan 2.9): ADR-0037's stops are facts of the
   opening read, its fence is the guard write, a one-write route's reservation is an
   `Insert ... ON CONFLICT DO NOTHING` in the same write. ADR-0037's phase 1 (mark-neutral) may
   ship first and needs no rework, since batch 2 keeps stage 1's literal path; phase 1 merges
   before batch 4 converts `_review` and `_governance`, and if it is late batch 4 converts its
   other modules first; whichever of the two merges second re-finds the simulator's seeds
   (`tests/sim/seeds.json`); phase 2 waits for ADR-0036 and raises the marks, and E3's
   invariants are stated against the marks current at each batch. Where D1 below moves the
   decision's record to a write that holds the lock for no round trip (batch 2b, parked behind a trigger),
   ADR-0037's stops for the record take its one-round-trip form (its section 1, point 4: each row
   inserted `WHERE NOT EXISTS` a covering stop), with two changes that ADR-0037's sentence naming
   this record states: the zero is not read after `COMMIT` but raised before it as
   `mendari.refused:stop` (point 2), so nothing of the refused try is kept, usage included, as
   on stage 1; the look-up of the decision's own earlier commit and then `StopsMoved` follow as
   ADR-0037 says. And the refusal carries the hold's id, the registry approval as 0 or 1 and the
   risk approval in force (point 2), so the rebuilt record names the hold and reads the override
   that stage 1 would for the same state under the lock, with no round trip added. The risk
   approval is taken as stage 1 takes it, the top by text (`ORDER BY expires_at DESC, id LIMIT
   1`), then compared with the stamp, its expiry read as `_decisions._instant` reads it: with
   an offset, as `timestamptz`; with none, as UTC (`::timestamp AT TIME ZONE 'UTC'`), never in
   the session's `TimeZone`. An expiry outside its grammar is `undecided`, answered by stage 1's
   form (D1). Batch 2b is parked (D1), so until it is built the record keeps stage 1's form and
   ADR-0037's stops in the opening read.
10. **Under row-level security (E7)** (plan 2.10): the organization is set in the opening by a
    parameterised `set_config`; the head is read and kept through one function each so that E7
    can move it to `chain_heads`. T5 holds it with forced policies (D4).
11. **Round trips outside the lock** (plan 2.11): D5, and the pool's check only after idle where
    the first trip commits nothing (T7).

And the plan's five decisions:

- **D1. Decided from T6, T8 and T9; its batch 2b designed, reviewed and parked behind a trigger.** The plan proposed keeping stage 1's form (the lock held
  across one round trip) for every site, and leaving "a write in no round trip held" behind
  group commit's trigger, the alternatives being a hash in SQL in one statement (T6), a sequencer
  (T8), and the evidence that SQL hashes as Python does (T9). The figures decide three things:
  - **The sequencer is refused** (T8). Without the lock, writers that hash after the head they
    read fork the chain, which the unique index on `prev_hash` refuses: 68 to 80% of their
    commits refused; 432 to 537 committed a second against the lock's 1,248 to 1,396 at 0 ms, and
    385 to 433 against 488 to 527 at 1 ms. A sequence with a second pass that hashes later
    commits fast (2,485 to 3,499 a second), but the refusal rests on its structure, not on the
    trial's figures: a hole in the sequence cannot be told from a writer still running until a
    sealer has waited out every transaction that could fill it, so `verify` cannot check what is
    not yet sealed (up to 7,965 rows here), every row is written twice, and the sealer is itself
    a second serializer: a lock after all. (The trial's other figures belong to its setup: the
    gaps it reports, up to 948, are every sequence value its writers' forced 5% rollbacks left
    since the start, which grow with the run, not holes above the sealer's frontier; its seal
    lag, 0.3 to 2.2 s at the median, is that of its own sealer, row-by-row updates of at most 500
    rows a pass that stop at the first hole.)
  - **The hash in SQL is admitted** (T9): on 100,000 events of all 88 kinds the two chains
    write, Python's hash and SQL's (`encode(sha256(convert_to(...)), 'hex')`, row by row and
    chained from the start in SQL alone) agree on every row read back from Postgres, straight and
    pooled, and the stored rows of SQLite and Postgres are equal byte for byte. SQLite has no
    SHA-256 in SQL: it keeps Python's hash, its one writer being in process.
  - **Stage 1's form stays the shape of every site whose Python decides from its reads** (every
    site of the plan's section 1.2 but the record): their work under the lock is reads, Python
    refusals and a write, which a single statement can only carry by rewriting each refusal as
    SQL.
  - **The decision's record in T6's form, id first ("sql+id"), is batch 2b: designed, reviewed,
    and parked behind a trigger.** `BEGIN` and `pg_current_xact_id()` in a round trip before the
    lock (ADR-0033 point 4's "the id first", so a cut answer is still looked up, D2), then, in
    one pipeline, `arrived`, the lock with `granted`, one statement that reads the head and the
    record's facts, stamps the time, hashes the events in chain order by a recursive `WITH` and
    inserts every row, and `COMMIT`. Two round trips a record, as stage 1; none held under the
    lock; no function, so no DDL and no mark, and a rollback is a release with no migration.
    SQLite keeps stage 1's form. Its design was reviewed in two lenses (chain integrity; cost
    and yield), each finding verified adversarially: approved with corrections, twelve findings
    kept, each resolved in the plan's section 5 (batch 2b, points 1 to 11 and its acceptance)
    and listed in its "Review" (I-1 to I-7, CY-1 to CY-5). What it must keep:
    - **`clock.chain_timestamp`'s contract.** Under an override that says so
      (`chain_uses_clock`) the stamp is the engine's clock, `utc_iso()`, a parameter the
      statement takes in place of its own time; the database's time is a second parameter,
      `$now`, null in production, which the property test pins so that the production branch
      (the database's time against the head) is compared too.
    - **One head-time grammar, in both forms** (I-1):
      `^[0-9]{4}-[0-9]{2}-[0-9]{2}T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](\.[0-9]{1,6})?(Z|[+-](0[0-9]|1[0-5]):[0-5][0-9])$`.
      It goes in front of `clock._instant` as well, a **deliberate narrowing of stage 1**: the
      regular expression and Postgres's cast refused different sets from Python's
      `fromisoformat` in both directions (tried on Postgres 16.16 and Python 3.12.12, the
      session's `TimeZone` America/New_York: `+20:00` passes a bare `±HH:MM` and Postgres raises
      `22009`; `23:59:60` and `24:00:00` Postgres takes as the next minute or day and Python
      refuses; `+0000`, `+00` and `,5` Python takes; seven fractional digits Postgres rounds and
      Python truncates). No release writes any of them: `utc_iso()` and the registry's
      `isoformat(timespec="seconds")` (both `+00:00`, the same in 0.1.2), Postgres's `to_char`
      and SQLite's `strftime` all match, which the older-releases job holds. In the statement
      the cast sits under a `CASE` branch, never behind an `AND`. A head that fails the grammar
      is `mendari.refused:head_time:<seq>`, `ChainHeadUnreadable` naming the row, as stage 1's
      `UncomparableTime` becomes today. A head that matches and still does not parse (a 30th of
      February, `22008`; `22007`, and `22009`, which the grammar's offset bound makes
      unreachable, mapped with it) raises from the cast, whose error names no row: the client
      answers it by one try in stage 1's form, which raises `ChainHeadUnreadable` naming the seq,
      Python refusing the same dates.
    - **`undecided`, answered by stage 1's form.** What the statement cannot decide exactly as
      stage 1 does (an approval's expiry outside its grammar, an id outside its form, a cast's
      error) writes nothing and is tried once in stage 1's form, which stays in the code as
      SQLite's path. It costs a round trip only where a row holds what no release writes, and
      makes the two forms equal by construction there.
    - **Typed ids in the refusal** (I-2, point 2), and **one `CASE` in stage 1's order**
      (I-5): `undecided`, `phi`, `retired`, `head_time`, `stop`.
    - **The epoch as conditional chain content, not a refusal** (I-3). Stage 1 raises nothing
      for it: where the opening finds the epoch unmarked, it marks it and chains
      `input_hash.epoch` first under `KEYS_CHAIN`. In the statement the marking row is in the
      hashed list only `WHERE NOT EXISTS` the settings mark, numbered after that condition and
      before it is hashed; the settings insert takes the same condition; the counts admit the
      pair together (settings 0 with n events, or 1 with n + 1); the statement returns whether
      it marked. Another process marking the epoch after the read before the lock is the first
      case, not a refusal and not a divergence.
    - **The approval's expiry read as `_decisions._instant` reads it** (I-4, point 9).
    - **The `usage_ledger` upsert in the same statement** (D3), and the events, notes, sealed
      inputs and usage as arrays (`unnest(...) WITH ORDINALITY`), so the statement is one fixed
      text from 1 event to `_APPEND_BATCH` (CY-1).
    - **The lock's hold and wait read at the server** (CY-4): `arrived` and `granted` in the
      pipeline, `ended` from the statement, into the session's `opened` and `ended`, so
      `PostgresBackend._lock_timed` reports them as stage 1's under the same kind, and the access
      line's `lock_held_ms`, group commit's trigger and the bench read the same figures.

    **What it yields, measured again as the engine would run it** (CY-1). T6's figures below were
    taken with server-side prepared statements (psycopg's default, `prepare_threshold=5`), which
    the engine never uses: every pool sets `prepare_threshold=None` (`core/db.py`) so that
    transaction-mode poolers work. Run again unprepared, with a fourth form ("full") carrying
    what the statement carries ("T6 again", under "Trials"), the record's statement held the
    lock 1.0 to 1.3 ms at the server at any distance (0.25 to 0.40 ms prepared, a lone caller
    measured again with `RV2B_PREPARE=5`; T6's bare statement 0.37 to 0.56 unprepared), and recorded, 4 processes x 16 callers, **1.27 to 1.50
    times stage 1's decisions a second at 1 ms** and 3.25 to 4.09 times at 5 ms, where every
    form but stage 1 is bound by two writers a process, not the lock. The ceiling where the lock
    binds is about 1000 / (h + c) a second against stage 1's 1000 / (the round trip + 0.4 + c):
    with h 1.0 ms and c 2 ms, about 1.1 times stage 1 at 1 ms ((1 + 0.4 + 2) / (1 + 2) = 1.13)
    and 2.5 at 5 ms ((5 + 0.4 + 2) / 3 = 2.47). By shape: **about nothing at the install and at
    1 or 2 processes**, where stage 1's lock does not bind (the engine's bench,
    `tests/baselines/bench_chain.json`: at 1 and 5 ms, lock share 0.31 to 0.61 and the wait at
    8 callers no longer than a lone caller's, at 5 ms each process's readers binding first; at
    0 ms the lock is busier and waited on, lock share 0.56 to 0.59 on 1 process and 0.737 and
    0.725 on 2, the wait at 8 callers over 2 processes 1.58 to 1.69 ms at the median against a
    lone caller's 0.45 to 0.49, which the install's non-inferiority rule holds); **a higher ceiling, conditional
    on c, where several processes or instances write to one database 1 to 5 ms away**: the
    hosted service, whose lock share at its peak is not measured ("Not decided here").
    ADR-0033 already measured a hold like this one (its function) at 1.2 and 0.9 times stage 1
    as served. The costs are paid when it is built: a second hash path beside `_chain_hash`, a
    large statement with its time grammar and refusals, a property test against stage 1 kept in
    the tests, a new way to read the hold, and the hash's and the plan's CPU moved onto the
    shared database, billed compute on Neon.

    **So batch 2b is parked**, as group commit is, behind **ADR-0033 point 5's trigger**, its
    condition 2 read the same way (the server's `lock_held_ms`, summed each second across every
    instance writing to one database, with c added a commit, over half the second; or the lock's
    wait over its hold at the median), with c measured where commits are paid (its condition 4).
    When it fires, the two are weighed against each other on those figures: both raise one
    ceiling, 2b by shortening the hold, group commit by sharing c. The owner may choose to build
    it ahead of demand; that choice is recorded if made. Built, it ships only on the engine's
    own bench, as a paired, interleaved A/B (the plan's section 5, batch 2b, "Acceptance"): at
    least 5 pairs a shape, a pair void where its arms' round-trip times differ by more than
    `SLOWER_PATH`, `verify` and `check_stop_order` after every shape (I-7); at a shape where the
    lock binds (4 processes x 16 callers at 1 and 5 ms, both routes, stage 1's lock share 0.85
    or more in the same run) its median pair ratio at least 1 + max(0.10, the arms' spread); at
    every existing shape (8 callers at 1 and 5 ms, 1 and 2 processes, and a lone caller at
    5 ms) no worse than that figure's own tolerance; at the install's shapes (0 ms: 1 process at
    8 and 28 callers, and 2 processes at 8) non-inferior within max(10%, the spread), its p95
    too (CY-2, CY-3). Whether to prepare its
    one statement explicitly on routes that keep prepared statements is decided then, on the
    deployment's route. Until then the record keeps stage 1's form, and statement 4's row says
    so; group commit's trigger is unchanged.
- **D2. The cut look-up for every session that writes with `COMMIT`** (plan D2), including the
  unchained writes of W's (d). T7 holds it: a write cut once the server committed it is looked
  up `committed` and not tried again; one cut while the server ran it is `aborted` and tried
  again; the usage row counts each write once.
- **D3. Usage stays in the chained write; its writers outside the lock commit in the same trip**
  (plan D3, W's (d)). No round trip and no commit added; `add_usage` saves its separate `COMMIT`
  trip.
- **D4. The head in `chain_heads` under E7**, decided in E7's record, from T5.
- **D5. A reading session whose statements are known before it opens goes in one round trip.**
  Writing sessions keep their trips (the counters' "both or neither"), but W's (d).

### D5 decision reads measured on 2026-12-13

Four lookups now each use the pool's validation trip and one complete
Postgres read transaction. They check the API key, the idempotency key
with its ordered parts, encryption key retirement and the current automation
approval. Each reads a separate snapshot. The transaction sends its
read-only `BEGIN`, enabled time limits, parameterized `SELECT` and `COMMIT`
in one pipeline. A failed or late pipeline returns no rows to the caller.
Credential expiry uses the application clock after checkout and again
at receipt. Approval expiry checks the same row and timestamp offsets as
the writer, using the application clock when the result arrives. The
request key reservation keeps the database clock.

The wire proxy measured two round trips per lookup on direct Postgres
16.16 and through transaction-pooled PgBouncer. Previously each used
four. A warm signed-in encrypted decision now takes 13 trips, down from
19. Supplying a fresh request key takes 18, down from 26. The session
counts remain five and seven respectively, including one chain write
with a single statement under its lock. The regression budget fell in
23 scenarios. SQLite continues to execute each lookup on its ordinary
connection. No counter or writer transaction was combined with a read.
These measurements cover round trips. Organization isolation has its own
[load requirement](../engineering-standard.md).

## Trials

Each on `mendari-pg-test` (Postgres 16.16) and through `mendari-pgbouncer-test` (PgBouncer
1.26.1, transaction mode), from a laptop of 10 cores shared with other work; a delay proxy
(`tests/support/delay_proxy.py`, in a process of its own where it times) counts round trips and
puts the database 1 or 5 ms away. The loads given are the 1-minute averages over a trial's
cases; `results/` records the 5 and 15 minute ones beside them.

| # | Question | Result | Decided |
|---|---|---|---|
| T1 | The opening as one pipeline | Held, both routes | Point 1 as planned; no fallback to composed literals |
| T2 | A count guard in plain SQL | Held, both routes and SQLite; one trap found | Point 2: the cast of a text built from the counts |
| T3 | Updates and deletes in one `WITH`; the eight same-table sites; the guard | Held, with the rule narrowed and a SQLite form fixed | Point 2; no same-table exemption |
| T4 | Bytes before the lock | Held; one second miss in 10 forced retries | Point 6 as planned |
| T5 | Forced row-level security, a non-owner role | Held; policies cost about 1% | D4 to E7 with the figures |
| T6 | The record hashed in SQL, one statement | Lock held 0.10 to 0.17 ms at any distance (a model, prepared) | D1: batch 2b designed |
| T6 again | T6 as the engine runs it: unprepared, the statement's real parts | Lock held 1.0 to 1.3 ms; 1.27 to 1.50 times stage 1 at 1 ms | D1: batch 2b parked behind a trigger |
| T7 | The check after idle; a write cut after its send | Held locally; hosted part the owner's | Point 11, D2 |
| T8 | A sequencer | Refused | D1 |
| T9 | 100,000 events hashed both ways | Every hash equal | D1 |

**T1, the opening** (`t1_opening.py`; load 2.8 to 2.9). With 1 to 6 parameterised reads (one
`FOR UPDATE NOWAIT`, one `= ANY` of a list), the opening was 1 round trip on the wire every
time, straight and pooled; every read's own `clock_timestamp()` was at or after `granted`; every
read gave its rows; `read - granted` was 0.16 to 0.83 ms. At 1 ms its 6 reads took 1.62 ms at the
median against a lone `SELECT 1`'s 1.41 (pooled: 1.88 against 1.54). Through PgBouncer, 640
sessions of 16 callers at once each ran their write on the opening's server process (`pid`
unchanged, 0 of 640 moved). A lock that ran out (`lock_timeout` 300 ms, refused after 307 to 311
ms) and a held row under `NOWAIT` (refused after 2.4 to 2.9 ms) both raised `LockNotAvailable`
(`55P03`), the rest of the pipeline did not run (a sequence after them unchanged), the
connection was `INERROR` until `ROLLBACK` and `IDLE` after it, and no advisory lock was left
held anywhere. With the lock held 400 ms by another session, `granted - arrived` read 392.6 to
406.4 ms in 10 tries (5 straight, 5 pooled).

**T2, the count guard** (`t2_count_guard.py`; load 2.4). The form that works: the write's main
query reads each write's count and, where one differs, casts a text built from it to an
integer, `('mendari.diverged: w_key expected 1 wrote 0')::int`. Psycopg raises
`InvalidTextRepresentation` (`22P02`) with that text as its message (names and counts only,
never a value), told apart from any other `22P02` by its prefix. **The trap**: a cast of a
literal (`'diverged'::int` in a `CASE`) is folded when the statement is planned and raises on
every write, the counts right or not; the text must be built from the counts. `COMMIT` sent after
it in the same pipeline does not run: the transaction is left aborted (`INERROR`) until
`ROLLBACK`, which the session's error path already sends, and nothing is kept, straight and
pooled. So the plan's words "the pipeline's `COMMIT` meets an aborted transaction and rolls it
back" are corrected: it is skipped, and `ROLLBACK` ends it. The guard cost 0.06 and 0.05 ms at
the median of 400 writes (0.773 against 0.712 ms; pooled 0.876 against 0.827). On SQLite each
statement's `rowcount` in process gives the same counts (`ON CONFLICT DO NOTHING` on a conflict:
0), and a differing count is rolled back.

**T3, the write's kinds** (`t3_write_kinds.py`; load 3.5 to 4.2), on the stores' real schemas
(unique indexes and writer triggers in place), each case three ways: one `WITH` on Postgres,
the same statements one by one on Postgres, one by one on SQLite.

- An `Update` of two rows by a values list and a `Delete` of two by key, beside an insert and the
  chained insert: the three agree, straight and pooled, once the values list names its columns
  `column1` ...: `UPDATE t ... FROM (VALUES ...) AS v(id, ...)` is a syntax error on SQLite
  (3.50.4, the one this Python carries); `AS v` with `v.column1` runs on both.
- **One row changed twice in one `WITH`** on Postgres, against SQLite one by one: two updates of
  one row, the first kept and the second silently counted 0 (SQLite: the second wins); an insert
  and an update of the same new key, the update counted 0 (SQLite updates it); an update and a
  delete of one row, the delete counted 0 and the row kept (SQLite deletes it); an update by a
  predicate (not a key) that matches a row another write inserts, the new row left out (SQLite,
  the insert first, updates it). A delete and an insert of one key agreed (the new row, on both).
  So the rule stands, and the expected counts (T2) catch each of the four silent cases.
- **The eight same-table sites**, as seven cases (the two ticket sites share one), each as the
  site writes it (an old row's id updated, a fresh id inserted; `add_part` as an upsert of its
  one key), 200 runs each with fresh ids, each run three ways: every run agreed on all three,
  straight and pooled (1,400 runs a route, 2,800 in all). No site needs the exemption at 2 that
  the plan held open for them; the ticket sites' case holds only with the housekeeping delete's
  cutoff before the inserted nonce, and they are admitted by the plan's section 2.5 (point 2).
- **The guard** (plan 2.2, 2.9), on tables shaped as ADR-0037's: a guard that finds its row lets
  its conditioned insert write; one that finds none (a stale generation) leaves it at 0 while the
  unconditioned usage upsert writes, and the transaction commits (usage kept), on both databases;
  a guard of two rows conditioned by its count; and the allowance, a guard whose predicate reads
  the parent table that a conditioned write changes, reading it as before either write on both.
  Every case equal on Postgres and SQLite.

**T4, bytes before the lock** (`t4_bytes_before_lock.py`; load 3.5 to 4.1). 100 uploads (1 to
32 MiB, one in five reusing an earlier blob, four uploaders), a purge of unreferenced blobs
under the lock every second, the pools as planned:

| | Lock held a version, ms, p50 / p99, by size: 1 / 8 / 32 MiB | Retries | Busy | Versions naming a missing blob |
|---|---|---|---|---|
| Today, straight | 8.0 / 11.6, 58.8 / 79.4, 240.1 / 261.9 | – | 0 | 0 |
| Before, straight | 1.4 / 3.3, 1.2 / 2.9, 0.9 / 2.1 | 9 | 1 | 0 |
| Today, pooled | 8.7 / 13.7, 67.5 / 103.3, 242.6 / 450.2 | – | 0 | 0 |
| Before, pooled | 0.9 / 4.7, 1.3 / 2.5, 0.7 / 2.3 | 10 | 0 | 0 |

Before the lock, a version holds it about 1 ms whatever its size; today the hold grows with the
bytes, 240 ms at 32 MiB on a local container. Every tenth upload was made to wait 1.2 s between
its blob and its session, so that a purge ran between: 9 and 10 retries, and once (straight) the
retry missed again (a second purge between the rewrite and the session), answered busy as the
design says (`StoreBusy`, which `retried` tries again). The two counters' one-row updates and the
four readers' keyed reads rose from a p99 of 1.9 to 2.2 and 1.4 ms with no upload to 6.0 to 8.3 and 4.8
to 5.5 ms during the uploads, alike for today and before (straight 6.0 against 7.1, pooled 6.2
against 8.3, for the counters): the separate pools keep their connections apart, as designed,
and what rises is the server's and the machine's work, which the pools cannot separate. Part B,
each case straight and pooled, held: an over-quota organization's 5 refused uploads left the
store's files as they were; a refused publish left no archive; a deleted version republished
was refused at the reader and its archive stayed deleted; a refused publish first then a
concurrent publish of the same archive (published after one retry, archive present), and the
reverse (the refused one kept the live version's archive); a republish whose reader check ran
before the original's publish and whose archive was written after the takedown (refused under
the lock, the taken-down bytes removed by its own session); `purge-archives` first then a
publish of the archive it removed (the publish's opening found it missing and wrote it again),
and the reverse (the purge's keyed predicate kept it). After each, no live version without its
archive.

**T5, row-level security** (`t5_row_security.py`; load 2.7). Policies forced on five tables, the
application a role that owns none (taken with `SET LOCAL ROLE` in the opening, since this
PgBouncer admits one user; a deployment logs in as the role), its organization set by
`set_config` in the opening, the head in `chain_heads` updated with the previous hash as its
compare-and-set. A decision's record, `revoke_api_key` and `create_invitation` each ran in 1
round trip for the opening and 1 for the write, with and without the policies, straight and
pooled: the policies add no trip and no statement. Two organizations, 4 callers each, 1,200
writes a run: the chain verified, `chain_heads` its last row, no error. Under the policies a head
read from `audit_events` itself sees the organization's own last row (pooled: seq 3,003 against
the chain's 3,006), which is why the head moves to `chain_heads` under E7. The policies cost the
opening 0.00 to 0.01 ms and the write 0.00 to 0.01 ms at the median of 600 (0.529 against 0.521
ms straight, 0.573 against 0.572 pooled). D4 is E7's, with these figures.

**T6, the record hashed in SQL** (`t6_hash_in_sql.py`; load 3.6 to 5.8). Its connections kept
psycopg's default, `prepare_threshold=5`, so every statement was prepared on the server after its
fifth run, which the engine never does ("T6 again" gives the figures as the engine would see
them, and D1 rests on those). A model decision: three
keyed reads on a reader, then its record (a decision row and three chained events, bodies made
canonical before the lock), with no `usage_ledger` upsert and no stop or refusal predicate, and
the head's time compared by a bare cast with the database's time always (D1 says what batch 2b
must keep instead). Three forms: stage 1 (w10p); "sql", one pipeline from `BEGIN` to
`COMMIT` (one round trip, no id first); "sql+id", the id in a trip before the lock. The lock's
hold for a lone caller, at the server, ms at the median:

| | 0 ms | 1 ms | 5 ms |
|---|---|---|---|
| Stage 1, straight / pooled | 0.35 / 0.42 | 1.59 / 1.67 | 5.90 / 5.95 |
| sql | 0.10 / 0.12 | 0.12 / 0.14 | 0.13 / 0.16 |
| sql+id | 0.10 / 0.13 | 0.13 / 0.15 | 0.16 / 0.17 |

Decisions a second, 4 processes x 16 callers, 8 s a shape, 2 writers a process:

| | 1 ms, as served (4 readers a process) | 1 ms, a reader each caller | 5 ms, as served | 5 ms, a reader each caller |
|---|---|---|---|---|
| Stage 1, straight / pooled | 573.3 / 538.9 | 572.9 / 540.0 | 157.3 / 154.2 | 156.0 / 154.2 |
| sql | 1,908.4 / 1,779.6 | 1,887.8 / 1,771.4 | 964.3 / 954.0 | 1,315.5 / 1,284.4 |
| sql+id | 1,714.5 / 1,636.6 | 1,698.8 / 1,597.1 | 697.0 / 682.4 | 695.2 / 683.4 |
| sql+id against stage 1 | 2.99 / 3.04 | 2.97 / 2.96 | 4.43 / 4.43 | 4.46 / 4.43 |

Stage 1 held the lock 88 to 96% of each second; sql+id 10 to 30%. At 5 ms sql+id is bound by
its two writers a process, each held two round trips a record (8 connections x about 87 records
a second), not by the lock. The chain verified after every run, 591,303 events in all, no link
broken and no time going back. A first run of this trial, without sql+id, is not kept and
its figures are not quoted.

**T6 again, as the engine runs it** (batch 2b's design review, CY-1; load 2.6 to 10.1, the
machine shared). T6's own functions and model decision, with `prepare_threshold=None` on every
connection and pool as `core/db.py` sets it, in databases of their own (`rv2b_<hex>`, dropped),
straight and through `mendari-pgbouncer-test`; and a fourth form, **full**: sql+id carrying what
batch 2b's statement carries (the events as arrays by `unnest ... WITH ORDINALITY`, one fixed
text; the epoch's mark as conditional chain content; the head-time grammar with the cast under a
`CASE`; a hold read over 50 lifted holds and a risk approval taken by text then compared, its
expiry parsed with and without an offset; the `usage_ledger` upsert; one `CASE` raising
refusals). The lock's hold for a lone caller, at the server, ms at the median, straight / pooled:

| | 0 ms | 1 ms | 5 ms |
|---|---|---|---|
| Stage 1, unprepared | 0.40 / 0.48 | 1.69 / 1.76 | 5.92 / 6.06 |
| sql+id, unprepared | 0.37 / 0.38 | 0.49 / 0.51 | 0.56 / 0.56 |
| full, unprepared | 1.01 / 1.03 | 1.02 / 1.09 | 1.31 / 1.28 |
| full, prepared (for comparison) | 0.25 / 0.35 | 0.30 / 0.29 | 0.40 / 0.35 |

The prepared row is a run of its own, a lone caller only (`RV2B_PREPARE=5`, psycopg's
`prepare_threshold=5`; load 2.3 to 2.5, `results/t6u_prepared.jsonl`), its p95 0.38 to 0.93 ms;
the unprepared rows are the main run (`results/t6u.jsonl`). Unprepared, the statement is parsed
and planned after the lock is granted, every record: about 0.7 to 0.9 ms of full's hold, and
enough at 0 ms to hold the lock longer than stage 1's model does.
Decisions a second, 4 processes x 16 callers, 8 s a shape, 2 writers a process, straight /
pooled:

| | 1 ms, as served | 1 ms, a reader each caller | 5 ms, as served | 5 ms, a reader each caller |
|---|---|---|---|---|
| Stage 1 | 542.0 / 525.3 | 539.5 / 518.5 | 155.9 / 150.8 | 154.0 / 151.5 |
| sql+id | 1,190.4 / 1,156.9 | 1,225.1 / 1,027.0 | 674.4 / 530.8 | 670.6 / 624.7 |
| full | 773.9 / 788.2 | 792.3 / 658.7 | 625.9 / 490.2 | 625.1 / 619.6 |
| full against stage 1 | 1.43 / 1.50 | 1.47 / 1.27 | 4.01 / 3.25 | 4.06 / 4.09 |

Stage 1 held the lock 87 to 95% of each second; full 62 to 80% (hold 0.99 to 1.12 ms at the
median under load), so at 1 ms full's own lock nears binding at about 1,000 a second less c; at
5 ms every form but stage 1 is bound by two writers a process. Repeated as served, three
interleaved pairs a shape (stage 1 and full alternating): full against stage 1 at 1 ms 1.49, 1.46 and 1.31 straight and 1.49, 1.46 and 1.51 pooled (medians 1.46 and 1.49), at 5 ms 4.07, 4.00 and 3.78 straight and 3.61, 3.98 and 4.01 pooled; the arms' spreads, (max − min) / median, 0.02 and 0.11 straight and 0.21 and 0.19 pooled at 1 ms, 0.02 to 0.07 at 5 ms (load 5.6 to 8.5). A spread of 0.21 on three runs is why the gate's margin is max(0.10, the spread), not a fixed 5%, and one pooled stage-1 run there held the lock 81% of the second, a run the gate would void (it asks 85%). The chain verified after
every run (377,560 events in the main run, 297,118 in the pairs), no link broken and no time
going back. Its script is `t6_unprepared.py` (`notes/plans/e3-trials/`), which imports
`t6_hash_in_sql.py`'s forms and adds the full one; `RV2B_PREPARE` (default `none`) sets the
prepare threshold, and its argument the run (`main`, `reps`, `holds`). Its output is
`results/t6u.jsonl` (the main run), `results/t6u_reps.jsonl` (the pairs) and
`results/t6u_prepared.jsonl` (the prepared lone caller).

**T7, the check after idle; a write cut after its send** (`t7_check_after_idle.py`; load 5.0 to
5.5). At 1 ms a reading session (D5, one pipeline) checked on every checkout took 2 round trips
and 2.98 ms at the median, and checked only after 1 s idle (here never idle), 1 and 1.45 ms
(pooled 2.92 against 1.52). Straight, a connection whose backend was ended while idle: after 2 s
the check found it dead and the pool took another (1 try); after 0.2 s (no check) or with the
check skipped, the session's first trip, which commits nothing, failed (`server closed the
connection unexpectedly`) and the session ran on a new connection (2 tries). Through PgBouncer a
server connection ended behind it is invisible to the client: the pooler opens another, and the
session's first trip took 13.5 to 18.9 ms instead of about 1.5. A W (d) write (`BEGIN` and its
id, then the usage upsert and `COMMIT` in one trip) cut on the client after the server committed
it was looked up `committed` and not tried again; one cut while the server ran it was looked up
`aborted` and tried again; three writes, two of them cut, counted 3, straight and pooled. The
hosted part (Neon's pooler, its compute suspended past `--idle-s`) is the owner's to run on a
preview branch.

**T8, a sequencer** (`t8_sequencer.py`; load 4.8 to 6.8). Forced: writer A took seq 1 and held,
B read the same head (both `prev_hash` the genesis), waited on A's uncommitted row in the unique
index on `prev_hash`, and was refused (`UniqueViolation`, `23505`) when A committed; with no hash
in the writers, B committed seq 2 while a reader saw `[2]`, then `[1, 2]`. 8 writers for 5 s:

| | 0 ms, straight / pooled | 1 ms, straight / pooled |
|---|---|---|
| No lock, the hash in the writer: committed a second | 431.8 / 537.2 | 432.6 / 384.8 |
| refused by the unique index (share) | 80% / 73% | 71% / 68% |
| A sequencer and a sealer: committed a second | 2,485.4 / 2,722.4 | 3,498.6 / 3,301.4 |
| sequence gaps left by forced rollbacks since the start, as a reader counted them (most) | 710 / 783 | 948 / 909 |
| unsealed rows a reader saw (most) | 7,342 / 7,965 | 2,426 / 4,253 |
| seal lag of the trial's sealer, ms, p50 / p99 | 2,059 / 2,842, 2,205 / 2,816 | 321 / 639, 879 / 1,482 |
| The lock (stage 1's form): committed a second | 1,396.4 / 1,248.4 | 526.8 / 487.6 |

The sealer skipped a hole only once every transaction running when it was first seen had ended
(`pg_snapshot_xmin` past the `xmax` read after the rows), and then skipped exactly the rolled-back
sequence values (710, 949, 783, 909); every chain verified once it caught up. The gaps row is
`max(seq) - count(*)` at each sample: every value the writers' forced rollbacks (5% of their
transactions) left, permanent once the sealer has passed them, so it grows with the run's
length; it is not the count of holes above the sealer's frontier. The seal lag is that of this
trial's sealer, which updates row by row (`executemany`, at most 500 rows a pass) and stops at
the first hole it cannot yet skip. The refusal does not rest on either figure: the ordering a
sequencer needs is a second pass that is itself one serializer, a second write of every row, and
a window in which committed events are outside the chain (D1).

**T9, hashed both ways** (`t9_hash_both_ways.py`; load 5.5 to 5.9). 100,000 events of the 88
kinds the two writer pins list (62 engine kinds, 27 registry kinds, `key.revoked` in both), each
payload built from its kind's pinned key paths with pinned values where listed, otherwise text
of every class (astral, combining, right-to-left, U+2028, every control character but NUL, the
chain's separator U+001F inside a payload), integers past 2**53, floats, booleans, nulls, empty
containers; 17,861 subjects not ASCII. Canonical JSON writes every non-ASCII character escaped
(86,466 payloads held a `\u` escape and none a raw non-ASCII byte), so UTF-8 is exercised by
the subjects. Chained by the engine's own `_linked`, written to the real `audit_events` on
SQLite and Postgres and read back: Python's hash equal on every row of both; the rows of the two
databases equal; on Postgres, the SQL hash of each row equal to the stored one (0 of 100,000
differ), and chained from the genesis in SQL alone over all 100,000 rows equal (0 differ),
straight and pooled.

## What it costs, and what it yields

What it yields: every exclusive session holds the chain's lock for one round trip and one
statement (the ratchet at 1 but the named exemptions); the decision's record, once batch 2b's
trigger fires and its bench passes, for none (where the lock binds: 1.27 to 1.50 times stage
1's decisions a second at 1 ms in the model, about 1.1 with a commit's c of 2 ms, more at 5 ms; about nothing at the install and
at 1 or 2 processes, D1); no wait under the lock on a row another session holds; a version's bytes off
the lock (about 240 ms at 32 MiB on a local container, more on a network); ten sessions off the
lock altogether. What it costs is the plan's section 6: a whole-suite Postgres run a batch (about
9 minutes there), about ten test files with today's code kept as each converted site's
reference, the simulator's seeds found again after each batch, a fourth pool (2 connections at
most, none while idle), a release more for the ten sites; and, only if batch 2b is built, its
own bench and property test, a second hash path, and the hash's and the plan's CPU on the
database (D1). No mark, table, event kind or payload key; no decision changes.

## Consequences

- The plan's batches stand. **Batch 2b** (plan section 5) is designed and reviewed, and parked
  behind ADR-0033 point 5's trigger: the record in T6's form, id first, on Postgres, keeping
  `chain_timestamp`'s contract under one head-time grammar shared with stage 1, point 2's
  refusals with typed ids, the epoch as conditional chain content, and a property test over what
  it changes, writing one `Prepared` through both forms (D1). Until the trigger fires the record
  keeps stage 1's form, and `clock._instant` keeps its present reading (the grammar lands with
  batch 2b, the narrowing being there to make the two forms refuse one set).
- Plan 2.2 is narrowed by T3 (the same-table rule) and corrected by T2 (`COMMIT` after a raised
  guard is skipped; `ROLLBACK` ends the transaction) and T3 (the values list's `column1` form).
- ADR-0036's `counters` pool keeps its one-row scope; `unchained` is new (point 5).
- ADR-0037's order is point 9's; if batch 2b lands, its stops for the record take its
  one-round-trip form with the zero raised before `COMMIT` and the ids carried (point 2), which
  ADR-0037's sentence naming this record states; until then they stay in the opening read.
- `docs/` states the byte quota's overshoot bound and the connection budget of point 5.

## Not decided here

- T7 through the hosted pooler with its compute suspended, and stage 1's own
  `scripts/trial_pooler.py` there: the owner's.
- What a commit costs where commits are paid (`c`, ADR-0033 point 5), how many requests an
  instance of the hosted service serves at once, the hosted database's and pooler's connection
  limits, and the lock's share at the hosted service's peak: evidence from outside this machine
  (plan section 7).
- When batch 2b is built: ADR-0033 point 5's trigger (or the owner, ahead of demand); whether it
  ships: the engine's bench as a paired A/B (D1); whether its one statement is prepared
  explicitly: the deployment's route, measured then.
- E4's and E7's own records (D4 among them), and the byte quota's exact form.

## Alternatives considered

- **Keep stage 1's form for the record too** (the plan's proposal for D1): what the record does
  until batch 2b's trigger fires, and the outcome if its bench says no. T6's prepared hold (0.10
  to 0.17 ms) made 2b look like 3 to 4.4 times stage 1; as the engine would run it, unprepared
  and with what the statement carries, it holds 1.0 to 1.3 ms, 1.27 to 1.50 times at 1 ms ("T6
  again"), and nothing where the lock does not bind.
- **Build batch 2b now, ahead of demand:** refused for now on those figures (D1); the owner may
  choose it, and the design is ready.
- **Prepare the statement on every route:** the engine prepares nothing so that
  transaction-mode poolers work; preparing brought a lone caller's hold to 0.25 to 0.40 ms at
  the median ("T6 again") where a route keeps prepared statements, decided per route when 2b is
  built.
- **ADR-0033 point 4's function**: the same hold as T6's statement, but DDL, so a new mark that
  fences every earlier release and cannot be taken back without a restore. T6 reaches it with no
  schema object.
- **A sequencer** (T8): refused, above.
- **The hash in SQL for every site**: each site's Python refusals would have to be rewritten as
  SQL predicates, 98 sites of reads and branches; the record is the one site on every decision's
  path, and the only one whose work under the lock is the hash and a few facts.
- **Composed literals in the simple-query opening** (T1's fallback): not needed, since parameters
  ride the pipeline.
- **Checking the counts after the commit** (T2's fallback): not needed; the guard raises before
  `COMMIT`.
- **A same-table exemption at 2** (T3's fallback): no site needs it.
- **Blobs in the write, bounded by `LOCK_WRITE_BYTES`** (T4's fallback): not needed.
