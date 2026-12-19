# The first writer of `mendari-engine/6`

Plan, 2026-12-16, read at `78c3653d`. It changes no source. The owner approved the new
engine storage format, built, released and rehearsed on test data. Migrating the production
database, keys, secrets, spending and any change to which decisions automate are not
approved. "A40" is [ADR-0040](../../docs/decisions/ADR-0040-replay-upgrades-and-recovery.md).
Paths under `core/` are in `src/mendari/`. Two reviews checked a first version. The last
section says what became of each finding.

## Objective

- Each decision release 0.6.0 makes keeps, in its own chained record, what is needed to
  judge it again, or says by a closed code that it could not.
- CI verifies a frozen corpus of records that the published 0.6.0 wheel makes again byte for
  byte.
- The `older-releases` job replays decisions the published 0.6.0 stored, with the next tree.
- No outcome, public answer, route, event kind or round trip changes.

**Requirement 7 cannot close when 0.6.0 ships.** Records from 0.5.2 lack the inputs, so
every old row is `legacy` at the first upgrade. Batch 8 closes it after publication.

The only supported predecessor is 0.5.2, which writes `mendari-engine/5` and
`mendari-registry/4` and recognises the queue layout.

## What exists

| Piece | Evidence |
|---|---|
| Closed member format, strict reader, `/2` record envelope | `core/replay_wire.py:20-29`, `259-275`, `376-407`, `710-737` |
| Capture of the final attempt | `core/replay_capture.py:381-432` |
| Offline replay, and a scan that checks the chained digest | `core/replay.py:297-365`, `core/audit/_replay_scan.py:86-171`, `301-322` |
| One commit statement, with the record's text and digest made before the lock | `core/audit/_decisions.py:199-259`, `385-410` |
| `/5` revision 1 (two queue indexes), recognised by 0.5.2 | `core/layouts.json`, `tests/test_layout_releases.py` |

Missing: the wire from capture to the store, the mark, and the proofs.

## 1. What enters `/6`

Rule: **the record change, plus only catalog objects 0.5.2 already recognises.** A40 wants
the predecessor's own suite to pass on the expanded schema, and 0.5.2 compares the whole
catalog exactly (`core/layout.py:99-112`). It refuses any added column, even a nullable one.

| Candidate | Decision |
|---|---|
| Replay member | **In.** Requirement 7. A new document key needs a mark |
| Two queue indexes | **In, both or neither**, in `/6` revision 0, if batch 0 passes its limits. 0.5.2 recognises this catalog, no shipped command installs the indexes, and having them in revision 0 makes both `/5` layouts converge. The organization index alone made one case far worse (`e7-trials/queue-recovery.md`), and the 500-row page was slower in one sample (242.99 ms against 164.57) |
| Row rules of requirement 10 | **Out.** 0.5.2 refuses the catalog. Races, lock cost, poolers and migration are open |
| Chain-head row | **Out.** One more write under the lock, and contention is open |
| Organization columns, row-level security, wrapped keys | **Out.** 0.5.2 refuses the catalog, and keys are not approved |
| Recovery tables, registry `/5` | **Out.** A40 gives them later marks |

This is one raise for replay, not the last one. The registry stays at `/4`.

## 2. The record

Two new root keys in the canonical JSON of `decisions.record`:

```json
"policy_replay": {"format": "mendari.policy-replay/1", "...": "..."},
"record_format": "mendari.decision-record/2"
```

- **Omission:** `format`, `branch: "unavailable"` and `code`: `no_basis` (a direct store
  call) or `bounds` (the facts did not become a member). No third stored code.
- **Chained and committed:** the keys go in before `_canonical(record)`
  (`_decisions.py:217-229`). The existing `record_sha256` covers them and the existing
  statement writes them. `answer_sha256` and every event payload stay as they are.
- **Size:** the demo's 600 members per profile are 1,818 to 2,046 bytes. The limits are
  1 MiB, depth 16 and 100,000 values (`replay_wire.py:23-26`).
- **PHI modes:** the same member in `off`, `hash` and `encrypt`. It is not sealed.
- **Erasure, purge and key retirement** leave it, as they leave the record.

### The engine's version is provenance, not a gate

`read` refuses a member whose `engine` is not in a fixed list (`replay_wire.py:29`,
`728-734`). A probe at this commit confirmed both consequences. With `__version__` at 0.6.0,
capture turns every decision into `bounds`. A valid member stamped 0.6.1 reads
`unsupported`. So 0.6.0, reached again by a plain rollback from a later release at the same
mark, could not read that release's records, which breaks A40's rule for a shared mark.

Before the first writer:

- remove `ENGINES`. Support is decided by `format`, `policy`, `arithmetic` and `spec` only;
- keep `engine` as a version string of at most 32 ASCII characters, matched whole against a
  pattern that takes every version `scripts/check_release.py` can tag;
- the published schema takes the same pattern in place of its `enum`;
- amend A40 and `docs/spec/replay.md:144-146`: a change of meaning raises `policy` or
  `format`, never only the engine's version.

### A record the reader cannot hold

The reader limits the whole record to 32 MiB, depth 65 and 1,000,000 values. Capture checks
only the member. A demo record whose input holds 1,000,001 zeros is 2,003,234 bytes, under
the default 4 MiB body limit, and reads `invalid`, as a damaged record does. So does a
direct `store.record` of a lone surrogate. (`decide` replaces one, `decision.py:1101`.)

- **Scan:** where the bytes match the chained digest and the record is only outside these
  limits, report `unavailable` with evidence `envelope`. Hash a record past 32 MiB in the
  same bounded ranges, without keeping it, so that it too is told from a damaged one.
  `invalid` then means a record that does not agree with itself, its digest or its row.
- **Writer:** count these at write time, by cause. 1,000,001 values need about 2 MB of text,
  so only a longer record needs the count, and an ordinary decision pays one length test.
- The detached reader (`--record`) cannot check a digest, so it keeps `invalid`. Its page
  says so.

### What the member reveals

It holds positions, closed codes, numbers, revisions and the agent's digest. It holds **no
other identifier**: not the decision's, an upstream decision's, an approval's or an
action's. It is not free of information:

- **Exact scores.** The record rounds to six decimals (`decision.py:261`). The member keeps
  all 64 bits of every confidence, score and probability. One number is already kept whole:
  the row's `confidence` column takes the unrounded value (`_decisions.py:234-242`, and
  `_verify.py:1006-1012` rounds it to compare).
- **Hidden digits.** An agent's service chooses its confidence, and Mendari does not round
  it (`providers/agent.py:789`). A careless or hostile service could place an identifier in
  the low digits, which no erasure removes.
- **Guessing.** Somebody who can run the same agent can compare a guessed input's scores
  with the kept ones. Six decimals already allow some of this. Exact values for every label
  make it stronger, and it outlasts the input and the hash key.

`docs/spec/replay.md`, `docs/deploying-with-phi.md` (its paragraph "without the key, guesses
match nothing" too) and A40 must say this. A test places an identifier past the sixth
decimal and records that it stays, as a known limit. Do not round only the member: replay
would then judge other numbers. Rounding before the policy could change decisions and is not
approved. The member appears in no view or export.

A40 allows an approval id in the member. The format has no field for one and the policy does
not read it. Amend A40.

On Python 3.14 the arithmetic profile is `native`, which the reader refuses. Decisions work
and store `bounds`. Document and count it.

## 3. Wiring

1. `Decision._record` computes the bytes once for each made or rebuilt result, outside
   `write()` (`decision.py:1509-1545`). A lost COMMIT's retry sends the same bytes, so
   `_recorded_already` still knows its own record.
2. No error in capture loses or changes a paid decision. The stored code stays `bounds`.
   The counter and the log line carry one closed cause: `size`, `arithmetic_profile`,
   `inconsistent`, `internal` or `envelope`. They never carry an exception's text. Today
   every such error becomes `bounds` with nothing said (`replay_capture.py:427-431`), so a
   defect would look like a limit.
3. `mendari audit replay` and the health details give the share of decisions omitted. The
   operator's page says to act on any `inconsistent` or `internal`.
4. `_prepared` adds both keys. With no bytes it stores `no_basis`.
5. `_base._record` drops both keys for every reader that shows a record. An exported record
   therefore no longer hashes to its event's `record_sha256`. The export's page says so.

Readers that do not go through `_base._record`:

| Reader | Rule |
|---|---|
| `_verify._kept` (`_verify.py:961-981`), `_decisions._recorded_already`, `_fhir_replay.py:52`, `_improvement.py:182`, `_replay_scan.py` | Hash or read the original text, whole |
| `core/_improvement.py:463-490` | **Keep the keys.** Its records go to the chain's check. `correction` picks fixed fields, so the exported case does not hold them |
| `_replay.py:439` | Builds an HTTP answer. Drop the keys |
| `_order.py:269` | Review, and give it one of the two rules |

A test lists every place in `src` that reads `decisions.record`, `SELECT d.*` included, each
as shown, integrity or scan. A new one fails it until it is classed.

## 4. Migration from `/5`

In one transaction: verify the exact `/5` catalog (revision 0 or 1), create whichever index
is missing, replace the fence, delete any `layout` row, set the mark.

- **Trap:** `_mark` leaves the `layout` row (`db.py:1516-1528`). A `/5` revision 1 store
  would reach `/6` with `layout=1` and be refused at its next open. Delete the row inside
  the existing DDL script, so the open keeps to its six statements.
- **Trap:** the fast queue read depends on `layout_revision == 1` (`_decisions.py:676`).
  Make it depend on the verified catalog holding both indexes.
- **Old records** stay byte for byte, carry no tag and read `legacy`. They are never
  rebuilt: a rounded score can cross a threshold. The log is not opened again.

**A server start never migrates an existing store.** A40 forbids `MENDARI_MIGRATE=on` from
starting an activation that needs a drain, and every raise of a mark fences older writers.
An empty database is still made. An older one opens read-only as `not_migrated` until
`mendari migrate` is run by name. `on` stays accepted and logged as having no effect.

That setting is on today in places that must be told:

- **Hosted production and previews** (`tasks/todo.md`, 2026-11-29). A preview's database is
  a branch of production's, so a preview of `/6` opens read-only with `not_migrated`. That
  is the expected state. Somebody who needs one to write runs `mendari migrate` by name on
  that preview's own database. `settings.py:427-433`, `server/vercel.py` and
  `deploy/vercel/README.md` change with this.
- **`docker-compose.yml:74` and `117`.** An existing development volume needs the named step.

**The fence.** A running 0.5.2 names writer 5, and each of its chained writes is refused and
rolled back. Unchained writes are not fenced, so every old process must be stopped first. A
cold 0.5.2 refuses the store.

## 5. Cost

| Measure | Limit |
|---|---|
| Round trips, statements under the lock | No change: `tests/test_round_trips.py`, the lock ratchet in `check` mode |
| Commit | Still one statement |
| Capture's processor time | p50 and p95 of `from_attempt` with the embedding and canonical text, for the demo agent, one with many labels, and one at the format's limits. Batch 0 writes the limits before the writer exists. The largest case must leave the record its time before the decision's deadline |
| Decisions a second, database 0 ms away | Before and after on one quiet machine, runs interleaved, 8 and 28 callers. Allowed fall: the larger of 5% and the spread of the runs before |
| Decisions a second, 1 and 5 ms away | `bench_chain.py --check` within its tolerances. Never re-baseline to pass |
| Bytes sent by one record | A constant of its own, `REPLAY_MEMBER_BYTES`: 1 MiB and 1 KiB for the keys |
| Reads | Bytes fetched and time for the 500-row queue page, statistics, workflow pages and `audit verify`, and the time the lock is held by a review, an action, an outcome and an erasure, with `/5` and `/6` records on both databases. Batch 0 writes the limits |

- **`--check` does not hold 0 ms.** Those figures are "Reported, never held"
  (`scripts/bench_chain.py`), as is one caller at 1 ms, and CI's baseline holds only 5 ms.
  Processor time shows at 0 ms, the one-machine install's shape, hence the separate gates.
  A reviewer's informal probe took about 0.3 ms a demo decision.
- **The bytes' bound.** Leave `RECORD_BESIDE_INPUT_BYTES` and its test alone: raising it
  would let held texts grow by 1 MiB unseen (`tests/test_lock_exemption_bounds.py:96`). Add
  the new constant in `_record_bytes()` and keep it out of `_reseal_bytes()`, since a
  re-sealed value holds no member. That test records by a direct call, which would store
  `no_basis`, so extend it with a member of exactly 1 MiB, passed as `Decision._record`
  passes one, beside the largest body and texts.
- **The ratchet's baseline** allows 1% of 109,373 bytes, less than one member, so it must be
  written again. Each site may rise by no more than the member in the test that set it.
- **Records more than double.** The four stored samples of 0.5.2 are 776 to 1,331 bytes. A
  typical row passes the size, about 2 KB, at which Postgres usually compresses values or
  moves them out of the row. Sessions that hold the chain's lock fetch the whole row
  (`_decisions.py:880-888`, used at `_review.py:86`, `235`, `364` and `_retention.py:137`,
  and `_review.py:555-563`). Where a figure passes its limit, select only the columns that
  session uses. Otherwise leave those reads alone.
- **Storage:** about 1.9 GB a million decisions before compression, and as much again in
  each uncompressed copy. Say so in the operator's page.

## 6. Site upgrade, failures and the way back

The two releases share a retry protocol, so `deploy/site/mendari-site` takes its branch for
a due migration. That branch lacks guards the retry cutover has. **A change of mark gets the
same guards at each of these places:**

| Lines | Guard |
|---|---|
| 789-795 | On resume with a recorded backup, refuse a running writer or another client **before** any stop |
| 947 | Do not stop writers again after that check, which would hide one |
| 958-961 | Verify the stopped trail |
| 988 | Check again, after the dump, that nothing is connected. `upgrade-backup` already checks before the dump (`deploy/site/jobs.sh:668-691`). What is open is the time from that check to the migration: a client there is seen only while it is still connected |
| 1010-1014 | Check marks and clients again after the image is recorded |

**A stale backup.** The upgrade takes backup B, the migration fails, and the store is still
`/5`. Somebody starts 0.5.2 with `docker compose up`, which does not read the pending
record, and it records decisions. `--resume` today stops it, keeps B, says B was "made with
writers stopped" and migrates. A later restore of B drops those decisions from the trail.
They survive only in the database kept beside it. An idle check cannot see a writer that has
already exited.

So: **a resume that finds the old marks never reuses a backup.** After the guards above it
takes a new stopped one and replaces the pending record. `upgrade.py` gains an action,
`renew`, which first verifies the pending record against the old backup, keeps its `prior`
and leaves the old dump in place. A cut during `renew` leaves the old record, and the next
resume renews again. This also covers writes that are not chained, which comparing chain
heads would miss. A same-mark retry cutover is unchanged. If the migration's reply was lost
and the store is already `/6`, B stays: 0.5.2 can write no chained event after the commit.
What remains open is a 0.5.2 started by hand after `upgrade-backup`'s own check, before the dump,
that has exited by the check at 988, or one started after that check and before the commit. No
check after the dump compares the database with what the dump holds, and a writer that came and
went leaves nothing an idle check can see. Its decisions stay in the live trail, and only a
restore of B would drop them. The install guide tells the operator to start nothing by hand while
an upgrade runs or is pending.

**A failure after the stop and before the intent has one outcome.** Today 958-961 ends with
every service stopped, nothing pending and no instruction. Only a failed backup starts the
old image again (967-976).

| Cut at | State | Way on |
|---|---|---|
| Stop not confirmed (947-949) | `/5`, some services may run | Check each writer, then run the upgrade again |
| Trail does not verify after the stop (958-961) | `/5`, stopped, nothing pending | Stay stopped. The message names the runbook and `start` |
| The check itself fails, or the backup does (958-976) | `/5`, original marks confirmed | The old version starts again |
| The check fails and the marks cannot be confirmed | `/5`, stopped | Nothing starts. Named in the message |
| Backup made, intent not confirmed (980-983) | `/5`, stopped | Inspect, then `upgrade --resume` if pending |
| A client connects after the dump (988) | `/5`, pending | Stop it, then `--resume`, which takes a new backup |
| Migration fails or its reply is lost (995) | `/5` or `/6`, each whole | `--resume` reads both marks. At `/5` it takes a new backup |
| Migrated, image not recorded (1004-1007) | `/6`, stopped | `--resume` |
| Recorded, finish not confirmed (1010-1018) | `/6`, stopped | `--resume`, or `start` once confirmed |
| New version does not start (1026-1030) | `/6` | Repair, then `start` |

- **Way back:** plain `rollback` refuses before changing anything. `rollback --restore`
  takes only that upgrade's own backup, drops later work and keeps the current database.
- **A restore brings erased data back.** An input or a note erased after the backup is in
  the restored database until the operator erases it again, and in the old dump until that
  expires. The kept database holds whatever it held at the rollback until `forget`. The script's last message and the
  runbook list these steps. `docs/operations/upgrades.md` must say it before the choice.
- **No restore** where the registry has signed or its history is uncertain. Repair forward.
- **Forward repair:** a second `/6` build replaces the first and all decisions survive.
  Never lower the mark.

## 7. Reading a scan after the upgrade

A store with 0.5.2 rows exits 2 on every scan, since `legacy` is not replayed
(`core/replay.py:50-56`). A damaged row exits 2 too, so the code says nothing there.

- **An impossible legacy row.** 0.5.2 is fenced after the migration, so an untagged record
  created after a tagged one is `invalid` with evidence `order`. This uses the chain's
  order, never the unhashed `writer`. An organization's scan compares within its own rows.
  The summary gives the first tagged row's place, and a resumed scan checks that row before
  using it. Without it the scan says the order was not checked and exits 2.
- **An option that accepts the legacy prefix** (`--accept-legacy`). `legacy` rows before the
  first tagged one do not raise the exit code. It still exits 2 if no row was replayed, or
  for any `invalid`, `unsupported` or `unavailable`. The default stays A40's.
- The upgrade guide gives this command and says which counts must be zero.

This goes in `_replay_scan.py` and the command, not in the gate modules.

## 8. Batches

Each is one pull request with failing tests committed first. Batches 0 to 3 keep mark `/5`.
Batches 4 and 5 are reviewed separately and reach `main` together.

`__version__` stays `0.5.2` until the release commit in batch 7. 0.5.2 writes no member, so a
member that says 0.5.2 can only come from a development build. A `.dev` version would be
refused by the site, which takes three numbers only (`mendari-site:266-268`).

### Batch 0. Evidence and decisions, no product change
- Take the result of 0.5.2's own suite, twice on its own stores and twice on the revision 1
  template for each backend (`e6-previous-suite.md`). Do not touch containers named
  `mendari-previous-trixie-*`.
- Measure both indexes at 1M events **on rows that carry a realistic member**: build, size,
  cost for each pending insert, the 500-row page, and the longest allowed organization,
  agent and decision ids on Postgres.
- Measure capture in memory, which already runs, and the reads of section 5 on `/5` and
  `/6`-shaped rows. Write every limit down here.
- **Keep the indexes only if** decisions a second stay within the benchmark's tolerance, both
  build in under 120 s on each backend, the longest ids insert and the 500-row page passes
  its limit. Otherwise drop both, declare `/6` revision 1 for them, and make the migration
  keep the revision it found.
- Amend A40: section 1's rule, the engine's version as provenance, no identifier but the
  agent's digest, the `envelope` and `order` evidence, what exact scores reveal, and the
  activation note of section 10.

#### Batch 0's limits, written 2026-12-16 before any measurement

No figure below had been measured when this was committed. The one earlier number is a
reviewer's informal 0.3 ms for a demo decision, which is **over** the first limit: the limit
comes from the allowed fall, not from the probe, and is not raised to fit it. A review of the
tool then added four limits (`reads.workflow_last.*` and `rates.waiting_fall`) and changed none.
Still nothing had been measured on a quiet machine, but a smoke run and the reviewer's own
counts were known: see "What may fail". "Rise" compares
`/6`-shaped rows with `/5`-shaped ones, or indexed stores with plain ones, in one run. The
tool holds the same numbers (`LIMITS` in `tests/support/engine_six_bench.py`), and a test fails
when this table and the tool differ.

| Figure | Limit | Why |
|---|---:|---|
| `capture.demo.p50_ms` | 0.25 | 5% (section 5's allowed fall) of the 4.94 ms one process spends on a decision at 202.27 a second, 0 ms away, 8 callers (`bench_chain.json`) |
| `capture.demo.p95_ms` | 0.5 | Twice the median: more means some ordinary decisions pay for a slow path |
| `capture.many.p50_ms` | 2.5 | One question of 255 labels, the manifest's most. A quarter of a lone caller's 9.89 ms decision |
| `capture.many.p95_ms` | 5 | Half of that decision |
| `capture.largest.p95_ms` | 500 | A record gets 2 s for its first try after the deadline, and its read-back 2 s, within the 6 s a stopping server waits. Capture may take a quarter of one try. It also holds the interpreter, and liveness must answer within 500 ms |
| `reads.bytes_per_record` | 2304 | Extra bytes for each record a read fetches: the largest demo member (2,046), the two keys (61) and one linked decision. More means a record is fetched twice |
| `reads.stats.extra_bytes` | 0 | `stats` reads no record |
| `reads.page.rise_p50_ms` | 25 | 500 rows, 50 microseconds each, on a page that took 165 to 243 ms |
| `reads.page.p95_ms` | 500 | The first page's limit already proposed for 1M events (`e7-trials/queue-recovery.md`) |
| `reads.stats.rise_p50` | 0.25 | It reads no record, but a full scan passes over larger rows |
| `reads.summary.rise_p50` | 0.5 | It parses every record of 30 days, and records more than double |
| `reads.summary.p95_ms` | 2000 | A person waits for this console page |
| `reads.workflow.rise_p50_ms` | 5 | A run opened by its first decision. One record is fetched, the opened decision's, and this one's member is the run's smallest |
| `reads.workflow.p95_ms` | 500 | As the queue's page |
| `reads.workflow_last.bytes_per_link` | 56 | The same run opened by its last decision, whose member lists every decision it follows. Allowed extra bytes: `reads.bytes_per_record` and this for each one. The longest entry without a shared prefix, `{"position":198,"state":"settled","version":"other"},`, is 53 bytes. At a run's most, 200 decisions, 13,448 bytes in all. More means the record is fetched twice |
| `reads.workflow_last.rise_p50_ms` | 5 | As the first decision's: it is still one record |
| `reads.workflow_last.p95_ms` | 500 | As the queue's page |
| `reads.verify.rise_p50` | 0.25 | Twice the bytes to hash and parse, among work that does not change |
| `reads.verify.p50_ms` | 30000 | 100,000 events, at the proposed 300 s for a million |
| `locks.rise_p50` | 0.1 | For each of a review, an ask, a start, an outcome and an erasure: the larger of this share and `locks.rise_p50_ms`. One such session for five decisions then costs the chain 2%, inside the 5% allowed |
| `locks.rise_p50_ms` | 0.2 | A hold near 1 ms cannot be told apart more finely |
| `locks.rise_p95` | 0.2 | The larger of this share and the next row |
| `locks.rise_p95_ms` | 1 | One late flush of the log on a shared disk is about this |
| `indexes.build_s` | 120 | **The plan's.** Read strictly: both builds added together, the slowest of three |
| `indexes.bytes_per_pending` | 400 | Two entries of about 100 bytes, in pages half full |
| `indexes.page.p95_ms` | 500 | The 500-row page, as above |
| `indexes.page.rise_p50_ms` | 25 | As above. The one earlier sample was 78 ms slower, so this can fail |
| `rates.fall` | 0.05 | **Section 5's,** 0 ms away, 8 and 28 callers: the larger of this and the spread of the plain runs. Automated decisions |
| `rates.waiting_fall` | 0.05 | The same rule where every decision waits for a person, in a store of 1M events. The strictest reading of section 5's allowed fall: in traffic where two in ten wait, such a fall is about 1% |

- **A pending insert** is held to the four `locks` rows: the hold of a decision that waits for a
  person, with both indexes against none, in a store of 1M events.
- **The indexed page must be the same page:** same rows, order and content as without them.
- **The longest ids** pass or fail. On Postgres the tool finds the longest agent id that `/5`
  takes with an organization of 255 bytes (`tenancy.MAX_ORG_BYTES`) and a UUID, all random so
  that they do not compress. The same row must insert with both indexes and be found again.
- **Decisions a second, 1 and 5 ms away:** the indexed runs against the plain runs beside
  them, each figure within its own tolerance in `tests/baselines/bench_chain.json`. Figures
  that file does not hold are reported only. Pooled rows are not measured here.
- **What each rate can show.** Both indexes hold only decisions that wait
  (`WHERE review_status = 'pending'`). The benchmark's own decisions are all automated and start
  on an empty database, so `rates.fall` shows **only** that the indexes cost an automated
  decision nothing. It says nothing of their upkeep. `rates.waiting_fall` does: every decision
  waits, and each run starts on its own copy of one store of 1M `/6`-shaped events. After each
  run the tool counts the entries of both indexes in the database (`pgstattuple`). It fails
  unless each holds every waiting decision, and as many more wait as were answered. The indexes
  are kept only if both rates hold. The decisions these servers record are `/5`-shaped, since
  no writer makes the other: the entries are the same.
- **The 0 ms gate of section 5 for the writer** needs the writer, so batch 4 takes it. Here it
  compares the two layouts.

**What the rows are.** The demo's own decisions, made by the real engine, copied with new ids,
organizations and times and written by the store's own `_prepared` and `_write`, many to a
statement. The chain, the sealed inputs and the notes are real and the store verifies. A `/6`-shaped
record differs by the two keys alone, with the member `from_attempt` made of that decision. Two in
ten wait for a person, as in the E7 recipe. The mark stays `/5`. Only databases the tool makes are
written, and it drops them. One workflow run of 200 decisions, the most a run holds, is kept for the
two `workflow` reads. A member lists every decision its own follows, about 50 bytes each, so the
run's last members are several times larger than the 2,046 bytes above. The read fetches the record
of the decision it is opened by, so it is timed on the run's first decision and on its last. Their
priority keeps them off the first page of 500: `reads.bytes_per_record` says nothing of a queue full
of long runs. One in ten is an input a standards check refused, since no rule of the demo blocks:
its member holds no evaluation and is smaller.

**Order of runs.** First the capture: the demo and the 255-label agent in turn, the largest after
every fiftieth pair. Then, for SQLite and after it Postgres, the reads and locks at 100,000 events:
`/5` and `/6` stores are filled side by side, each figure is taken in the order 5, 6, 6, 5, and one
unrecorded round warms both. Both stores are vacuumed, analyzed and checkpointed before the first
sample, and the run's own Postgres has autovacuum off in this stage and in every other that uses a
filled store. Otherwise the server finishes with the store filled first and works on the second
during its samples, which no order of samples removes. Then the indexes at 1M events of `/6`-shaped
rows, on two copies of one store, in the same alternating order. Last the decisions a second: plain,
indexed, indexed, plain, for six runs of each, first automated decisions and then ones that wait.
Before each stage the tool waits, at most 20 minutes, for the load its last stage left to fall.

**One command,** from a clean checkout, with nothing else running:

```sh
caffeinate -is uv run --frozen python scripts/bench_engine_six.py \
  --out var/qualification/engine-6-evidence.json
```

It refuses, before it makes anything, a dirty checkout, a one or five-minute load over 3 on ten
cores (0.3 for each core), and less than 60 GiB free. It then keeps 60 GiB free beside up to 24 GiB
of its own, so it needs 84 GiB at the start. Each worker stops at 3 GiB of memory, and the tool's
own Postgres container is held to the same. The guard asks twice a second for the worker's memory
and this machine's free space. The server's own disk takes a `du` inside its container, so it is
read before and after each worker and at most every 30 seconds while one runs. The report is a new
file: the tool refuses a name that exists. Each stage is judged, and what is over its limit printed,
as soon as the stage ends. It exits 1 when a figure passes its limit, 2 when it could not measure.
`--check-machine` only says whether the machine is ready.

**One run decides.** A figure over its limit is over. It may be taken again once, whole stage,
only where the report shows the machine was busy, and both results are kept:

```sh
caffeinate -is uv run --frozen python scripts/bench_engine_six.py \
  --stage indexes --repeats var/qualification/engine-6-evidence.json
```

This writes `engine-6-evidence.indexes-again.json` beside the first report, which it names with
its digest. It refuses a second repeat, a repeat of a repeat, and a report of another commit.
`--stage` with `--out` takes one stage or several by themselves, so the run may be split, each
stage still taken once for a commit. Cache state is not
controlled, so first reads after a restart are not covered, nor is a pooler or a distant database
for the reads and locks.

**What may fail.** Smoke runs on a busy machine (load about 18) are no evidence, but they warn:

| Figure | Smoke, busy | Limit |
|---|---:|---:|
| `capture.many` p50 | 5.01 ms, and 6.78 in the reviewer's 600 samples | 2.5 |
| `capture.many` p95 | 6.19 ms, and 10.90 | 5 |
| `capture.demo` p50 | 0.37 ms, and 0.48 | 0.25 |
| `capture.demo` p95 | 0.56 ms | 0.5 |

The 255-label capture is furthest over, at twice its limit or more, and it is processor time.
The indexed page (78 ms slower in one earlier sample) may fail too. **If a capture figure
fails,** its limit stays. Batch 4 does not start until capture is made cheaper and the stage
passes at the new commit. If it cannot be made to pass, the owner decides with the figures.
Capture takes seconds, so it may be taken first, by itself (`--stage capture --out ...`), and
the other three stages after it. The index decision does not depend on it.

`--smoke N` makes the same stages at N events with a few samples, on any machine. Its report says
`"evidence": false`, judges nothing, and proves only that the tool runs.

#### Batch 0's results, measured 2026-12-17

**The run.** One run of the one command, all four stages, commit `2479c05b` (main after #522;
the tool and its limits as #519 left them), from a clean worktree, 10:13 to 11:18 EST. Machine:
Apple M2 Pro, 10 cores, 16 GiB, macOS 27.4 (arm64), Python 3.12.12, SQLite 3.50.4, the tool's
own Postgres 16.16 container (the installs' pinned image). The evidence's own figures:
`peak_scratch_bytes` 6,737,167,168 (6.27 GiB), `minimum_free_bytes` 125,490,208,768 (116.9 GiB).
Exit 1: 74 figures hold, 11 do not. No limit was moved and no stage was taken again. "No busy
stage" (the `--repeats` condition) was read by one criterion: the tool's `_quiet` gate, which
holds each stage until the one- and five-minute loads are at most `LOAD_PER_CPU` times the cores,
0.3 × 10 = 3.0 (`tests/support/engine_six_bench.py:126`, `refusals` and `_quiet` at 1016-1024 and
1047, called at 1272 and 1277), let every stage start. The stage-end loads below include the run's
own work, so they are not that criterion, and the reads stage was not sampled from 10:15 to 10:38.

**The load.** The run waited until `--check-machine` said ready (4 minutes of waiting at 2.7 to
3.3). At each stage's end, one and five minutes: start 2.3/2.9, capture 2.5/2.9, reads SQLite
3.0/3.0, reads Postgres 5.8/5.4, indexes SQLite 1.7/2.7, indexes Postgres 2.7/3.0, rates 4.1/4.1;
the tool's `_quiet` held each stage until the load its last one left had fallen. Sampled each
minute from 10:39 (40 samples, one-minute load 1.9 to 7.6, mean 4.3; `load-samples.log`), besides
the run's own processes (its Python workers, Docker's virtual machine and backend), every other
process at a quarter of a core or more in a sample (each sample lists the five busiest):

- macOS's XProtect scanners, 58.5% to 97.3%, in every sample from 10:44 to 10:57 but 10:45,
  10:52 and 10:53, during the automated rates runs (interleaved plain and indexed);
- ANECompilerService 87.8% (10:45), in an automated indexed run;
- tccd 28.5% (10:50), in an automated plain run;
- spotlightknowledged.updater 95.9% (10:58), in an automated plain run;
- PerfPowerServices 87.3% (11:12:04), inside a waiting plain run (11:11:14 to 11:12:05);
- T3 Code 56.6% (11:15:04), inside a waiting plain run (11:14:38 to 11:15:31).

At the start (`processes-at-start.txt`): a Chrome renderer at 20.3%, WindowServer 15.7%,
coreaudiod 7.4%, other Chrome helpers, corespeechd, and VTDecoderXPCService (video decoding).
Nothing was sampled between 10:15 and 10:38 (reads), beyond the stage loads above. No pytest,
build or other Docker work ran.

**Raw outputs,** untracked, in the main checkout's
`var/qualification/foundation-20261216/engine-6-batch0/`: `engine-6-evidence.json` (sha256
`85abcc14dab5c0b230f88b36f6bea5a5d5fadaffb3a707ccefe51ee11371f6cd`), its stdout and stderr,
`machine-wait.log`, `processes-at-start.txt`, `load-samples.log`, and the separate
`bench_chain.py --check` below (`bench-chain-check.json`, sha256
`7aadd487f843c46e64dc46f225bc6780035ddd0d99a615e788aed1cd85b46728`, its log and its machine log).

**Capture** (2,000 samples, the largest 40):

| Figure | Measured | Limit | |
|---|---:|---:|---|
| capture.demo p50 | 0.336 ms | 0.25 | **over** |
| capture.demo p95 | 0.444 ms | 0.5 | holds |
| capture.many p50 | 4.654 ms | 2.5 | **over** |
| capture.many p95 | 5.091 ms | 5 | **over** |
| capture.largest p95 | 166.8 ms | 500 | holds |

Largest member 842,166 bytes (record 349,929); the 255-label member 32,830 (record 6,140); the
demo's 2,046 (record 1,476). As written above: these limits stay, and **batch 4 does not start**
until capture is made cheaper and this stage passes at the new commit.

**Capture, made cheaper** (`74fc7b2d`, the stage alone, the same sizes, 2026-12-17 12:34 EST,
load 1.97 and 2.22 against the tool's gate of 3; report sha256
`36339f10d9ac868a0d3610405414be5a140dc7b243de81cef3f6712c235dc0dd`). It is the second run of the
stage on this work, each at its own commit: `70f33110` gave 0.198, 0.230, 2.097, 2.219 and
79.2 ms (sha256 `bec1f3578d614f6e673448566808eff009c90b9a375ff28e89ec68386f428037`), and
`74fc7b2d` only renamed words the vocabulary rule refuses, so the stage was taken again at the
commit that lands. The members are byte for byte those of `2479c05b`
(`tests/test_replay_capture_cost.py` sets the old code against the new;
`replay_corpus.py --check` re-derives every set).

| Figure | At `2479c05b` | At `74fc7b2d` | Limit | |
|---|---:|---:|---:|---|
| capture.demo p50 | 0.336 ms | 0.200 ms | 0.25 | holds |
| capture.demo p95 | 0.444 ms | 0.227 ms | 0.5 | holds |
| capture.many p50 | 4.654 ms | 2.157 ms | 2.5 | holds |
| capture.many p95 | 5.091 ms | 2.216 ms | 5 | holds |
| capture.largest p95 | 166.8 ms | 82.3 ms | 500 | holds |

The time went to the writer reading its own member back (the reader's character scan, now a
quick reading of canonical text with no escapes, every other text through the old checks), the
canonical key walk done twice, `list.index` over 255 labels and a per-rule loop in
`replay_arithmetic.mass`. The 255-label median has the least room, 14%. Capture no longer holds
batch 4; the reads above and the pending insert's lock still do.

**Reads and locks,** 100,000 events, `/5`-shaped against `/6`-shaped (p50, ms):

| Read | SQLite /5 to /6 | Postgres /5 to /6 | Extra bytes a record | Result |
|---|---|---|---:|---|
| 500-row page | 33.7 to 60.9 (rise 27.2) | 94.3 to 132.8 (rise 38.4) | 2,141.5 | **over** both (rise limit 25 ms); p95 77.3 and 156.7 hold (500) |
| stats | 201.9 to 242.4 (+20.0%) | 135.1 to 140.7 (+4.1%) | 0 | holds (0.25) |
| summary | 385.5 to 945.9 (+145%) | 502.9 to 1,349.2 (+168%) | 1,845.0 | **over** both (0.5); p95 972 and 1,464 hold (2,000) |
| workflow, first | 2.05 to 2.33 | 3.28 to 3.19 | 1,886 | holds |
| workflow, last (199 links) | 2.04 to 2.31 | 3.24 to 3.27 | 11,886 (allowed 13,448) | holds |
| audit verify | 4,062 to 6,126 (+50.8%) | 4,915 to 7,855 (+59.8%) | 1,835.8 | **over** both (0.25); p50 holds (30,000) |

Every read's bytes a record hold (2,304); `stats` fetches none. Every lock holds on both
backends: the largest p50 rise is a start on Postgres, 1.128 to 1.302 ms (allowed 0.2), and the
largest p95 rise a review on Postgres, 0.150 ms (allowed 1). Six reads are over: the page,
summary and verify, on each backend. They are recorded as over, with no other status; what
follows from them is left to the owner. No limit is moved.

**Reads, the readers made cheaper** (#529, measured at `bdbf3801`, the stage alone, the same
sizes, 2026-12-17 13:04 EST, load 2.2 and 2.5 against the tool's gate of 3; report sha256
`9ba4e46d5715c1c95d03792131b39f68d5d3e85f07a8e390b71e4fd47050f270`, the only one at that
commit; the commit that landed, `6635ff95`, changed only a test contract). None of the six
fetched a column it does not need: the member is in `decisions.record`, which all three read.
The cost was Python work on the member and, on Postgres, TOAST. `_record` now drops the
store-only keys before the depth bound's walk, verify compares the chained digest with the hash
of the stored text (section 3), and the summary parses only a record whose text could hold a
phrase it counts.

| Read (SQLite / Postgres) | At `2479c05b` | At `bdbf3801` | Limit | |
|---|---|---|---|---|
| 500-row page, p50 rise | 27.2 / 38.4 ms | 12.6 / 21.4 ms | 25 ms | holds / holds |
| audit verify, p50 rise | +50.8% / +59.8% | +15.4% / +21.8% | 25% | holds / holds |
| summary, p50 rise | +145% / +168% | +54.9% / +110.0% | 50% | **over / over** |

52 figures hold and 2 do not; every lock holds. The summary is over on both stores: to read a
record's `reasons` it reads the member with it, and on Postgres it detoasts every row. The exact
ways out are a catalog change section 1 forbids (the member outside `decisions.record`, or the
reasons' flags in columns) or a change of a public answer. The limit stays; the owner decides,
with the pending insert's lock and the two indexes, before batch 4.

**The two queue indexes,** 1M `/6`-shaped events, 89,430 waiting:

| Figure | SQLite | Postgres | Limit | |
|---|---:|---:|---:|---|
| both builds, slowest of three | 5.30 s | 0.80 s | 120 | holds |
| bytes a pending decision | 199.0 | 248.3 | 400 | holds |
| 500-row page p50, plain to indexed | 36.0 to 34.2 (rise -1.7) | 333.8 to 48.9 (rise -285.0) | 25 | holds |
| 500-row page p95, indexed | 50.6 ms | 69.6 ms | 500 | holds |
| same page, rows and content | yes | yes | | holds |
| pending insert's lock, p50 rise | -0.25 ms | **1.43 ms** (2.00 to 3.42) | 0.2 | **over** on Postgres |
| pending insert's lock, p95 rise | -0.62 ms | **1.75 ms** (3.12 to 4.88) | 1 | **over** on Postgres |
| longest ids, Postgres | | inserted and found | | holds |

The longest ids: an organization of 255 bytes, an agent id of 2,662 characters (the longest `/5`
takes beside it), a 36-character decision id, all random, inserted with both indexes and found.
Index sizes at 1M events: SQLite 7.5 and 10.3 MB, Postgres 9.4 and 12.8 MB.

**Decisions a second** (`scripts/bench_chain.py`, six runs of each layout, interleaved, 8 s a
line), indexed against plain beside it:

| Line | Automated: plain, indexed, fall | Allowed | Waiting (1M events): plain, indexed, fall | Allowed |
|---|---|---:|---|---:|
| 0 ms, 1 proc, 8 callers | 174.2, 176.5, -1.3% | 5% | 178.6, 180.2, -0.9% | 5% |
| 0 ms, 1 proc, 28 callers | 166.2, 168.9, -1.6% | 5% | 167.1, 166.0, 0.6% | 5% |
| 0 ms, 2 proc, 8 callers | 336.5, 341.1, -1.4% | 5% | 321.4, 320.8, 0.2% | 5% |
| 0 ms, 1 proc, 1 caller | 111.0, 114.8, -3.5% | reported | 92.8, 92.0, 0.8% | reported |
| 1 ms, 1 proc, 8 callers | 192.3, 193.0, -0.4% | 9% | | |
| 1 ms, 2 proc, 8 callers | 279.0, 280.8, -0.6% | 11% | | |
| 1 ms, 1 proc, 1 caller | 32.7, 32.4, 0.9% | reported | | |
| 5 ms, 1 proc, 1 caller | 11.04, 11.12, -0.8% | 12% | | |
| 5 ms, 1 proc, 8 callers | 86.0, 86.4, -0.5% | 6% | | |
| 5 ms, 2 proc, 8 callers | 99.97, 100.03, -0.1% | 5% | | |

Every held line holds, both `rates.fall` and `rates.waiting_fall`. After each waiting run both
indexes held every waiting decision (the tool's `pgstattuple` count); after each automated run
both were empty. Pooled rows are not part of these limits. Separately, the plain tree was held to
`tests/baselines/bench_chain.json` with `--check` on Mendari's Postgres 16.16 test server and its
PgBouncer (three runs, 11:20 to 11:30 EST, load 1.4 to 3.6 at the start and end, no other work):
it holds, but what it holds is only the 1 and 5 ms lines, direct and pooled, and of those one
caller at 1 ms is reported only (`bench-chain-check.log:119-130`). `--check` does not hold
0 ms (above, under section 5's measures). Reported only, at 0 ms, one process, 8 callers, direct:
180.2 decisions a second, against the baseline's 202.27, the figure from which the
`capture.demo.p50_ms` limit is derived. Round trips for a decision fell from 19 to 13 against
that baseline, which `--check` reports and which was not rewritten here.

**The indexes: not decided here.** The four keep conditions of batch 0's rule above hold:
decisions a second within the benchmark's tolerance (automated and waiting), both builds under
120 s on each backend (5.30 and 0.80 s), the longest ids insert on Postgres, and the 500-row page
passes its limits (p95 50.6 and 69.6 ms, rises -1.7 and -285 ms, the same page). The pending
insert's limit is over on Postgres: its lock hold rose 1.426 ms at p50 and 1.753 ms at p95,
against an allowed 0.2 and 1. Section 1 keeps both indexes in `/6` revision 0 only "if batch 0
passes its limits", and it does not pass this one. Keep or drop is the owner's, with these
figures, before batch 4; no revision is declared for them here.

**Not measured:** Postgres 18 (the tool runs only the installs' pinned Postgres 16 image,
`tests/baselines/postgres.json`, and the limits name no other server; running it on 18 needs a
change to the tool, which was not made); a pooler for the reads, locks and indexes, as written
above; first reads after a restart. Batch 0's 0.5.2-suite part and the A40 amendment are not part
of this run.

**The owner's decisions on batch 0** (2026-12-17, in chat, on the figures above):

1. **The two queue indexes stay** in `/6` revision 0. They took the 500-row review page on
   Postgres from 333.8 to 48.9 ms at 1M events; the pending insert's lock hold rise (1.426 ms at
   p50, 1.753 at p95, against 0.2 and 1) is accepted for them. Only decisions that wait for a
   person pay it, and the benchmark held at 1 and 5 ms. Their cost under concurrent load on the
   specified host is for the 1M and 10M runs (requirement 14).
2. **The validation summary's rise under `/6` is accepted** as an exception (+54.9% on SQLite,
   +110.0% on Postgres, against 50%). Its p95 ceiling of 2,000 ms still binds (355.9 and 678.0 ms).
   The reasons' flags move to columns at the next catalog change, when that cost is paid anyway.
3. **No objection to the evaluation-job expiry** (#532): 30 days from creation, and a job whose
   paid work ended but which stayed `running` that long is failed.

Every other limit stands. Batch 4 may start.

### Batch 1. Every reader accepts a `/2` record
- **Tests first:** `tests/test_replay_surfaces.py`, with records built by hand. JSON, FHIR,
  CDS, retry, export, statistics and the improvement dataset are identical with and without
  the keys. Verification still catches a changed or removed member. The list of readers of
  section 3. In `tests/test_replay_scan.py`: a future patch version reads `same`, each
  envelope limit and one past it, `order`, the accepted prefix, a resumed scan.
- **Files:** `core/audit/_base.py`, `_replay.py`, `_order.py`, `_replay_scan.py`,
  `core/_improvement.py` (test only, unless it fails), `core/replay_wire.py`, `cli.py`,
  `docs/spec/policy-replay.schema.json`, `docs/spec/replay.md`, `tests/test_gate_constants.py`.
- **Proof:** both databases. No contract snapshot changes but the member's schema.

### Batch 2. Migration rules
- **Tests first,** with a fictional later mark: both layouts converge, the `layout` row
  goes, a failure at each statement leaves the old store whole, a server start migrates
  nothing.
- **Change** `tests/test_migrate.py:746` and `781`, `tests/test_layout_bridge.py:240`,
  `tests/test_vercel.py:22-33` and `tests/test_deploy.py:418`, which rely on a start that
  migrates. The layout bridge test keeps its assertion that neither store changes.
- **Keep** `tests/test_migrate.py:655`. Its four threads open the stores with
  `migrate=True`, as the named step does, and prove that it migrates once. Rename it.
- **Files:** `core/db.py`, `core/audit/_decisions.py` (the fast read's condition),
  `settings.py`, `server/app.py`, `server/vercel.py`, `cli.py` (its help), `errors.py`,
  `docker-compose.yml`, `deploy/vercel/README.md`, `docs/operations/upgrades.md`,
  `docs/deploying-with-phi.md`, ADR-0028.
- **Proof:** full suite on SQLite and Postgres 16, the hosted list on 18.

### Batch 3. Tests follow the current mark
- Replace a fixed `/5` with `ENGINE_SCHEMA` where a test means "current". Keep `/5` where it
  means history.
- **Proof:** green at `/5`. Then a trial raise on a throwaway branch lists what still fails,
  which completes batch 5.

### Batch 4. The writer and the mark
One change: splitting it would give one mark two meanings.
- **Tests first**
  - The **stored** member equals the final attempt after a moved hold, a moved approval, a
    lost COMMIT and the rebuild limit. A fault planted in capture still records the
    decision, with its cause counted. Each cause has a case.
  - `__version__` matches the member's pattern. The 600 demo decisions give 600 members, no
    omission and unchanged outcomes. A store written by `decide` scans `same` or
    `no_policy`, with `invalid` and `unavailable` both zero.
  - `tests/test_replay_privacy.py`, **blocking, through the real writer.** `Decision.decide`
    into a real store in `off`, `hash` and `encrypt`. Canaries in the input, evidence,
    outputs, arguments, undeclared action names, hold and origin reasons, governance
    reference, provider errors, limitations and site codes. Each branch: policy, refused,
    unreadable, rebuilt, unavailable. Read the raw `policy_replay` bytes from the database,
    and again after erasure, purge and key retirement. No canary and no decision, upstream,
    approval or action id is in them, nor in a log line or metric when capture fails. The
    hidden-digits case of section 2 is recorded there.
  - The largest record of section 5 is within its bound, with nothing in `BYTES_OVER`.
  - `tests/test_replay_inputs.py`: the list of inputs not yet persisted becomes empty.
  - `tests/test_engine_six.py`: `/1` to `/5`, at both `/5` layouts, reach one exact catalog.
    Every old row, event, hash and leaf is unchanged. `/6` less its fence equals `/5`
    revision 1, object for object.
- **Files:** `core/decision.py`, `core/replay_capture.py`, `core/audit/_decisions.py`,
  `_schema.py`, `core/db.py`, `core/layouts.json` with its digest in `core/layout.py`,
  telemetry, the health details, `CHANGELOG.md`.
- **Pins:** new `tests/pins/mendari-engine-6.json` (`/5` untouched), a stored schema for
  record `/2` beside `/1`, lock bytes.
- **Proof:** Postgres 16, 18 and the pooler, round trips unchanged, every gate of section 5.

### Batch 5. Tests written for equal marks

| Today | Becomes |
|---|---|
| `test_older_releases.py` | Its 4 fence cases run and 2 sharing cases skip, with no edit |
| `test_older_registry.py`, `test_older_releases_rule.py` | Unchanged |
| `test_older_digest.py` | 0.5.2 writes, the store migrates, this tree reads. The reverse open is refused |
| `test_retry_predecessor.py` | Keys begun under 0.5.2 are answered here after migration. A paused 0.5.2 is fenced and releases nothing |
| `test_layout_releases.py` | The release's store is due for `/6`. Its own `migrate` refuses the newer mark |
| `scripts/check_layout_suite.py`, hook and cohorts, CI `layout-run` | `/6` has only revision 0. Revision 1 stays as a `/5` template to migrate from |
| `test_site_upgrade.py`, `test_site_cutover.py` | 5.0 to 6.0 and 5.4 to 6.4, with stand-in images |

- **The stale backup is the first failing test here,** in `tests/test_site_cutover.py`, in
  section 6's exact order: once with the writer still running, once with it exited. Then
  each row of that section's table, and a client that connects after the dump. The fix to
  `deploy/site/mendari-site` and `upgrade.py` is in this batch, not batch 7.
- `tests/contracts/releases/0.5.2/*` stays frozen.
- **What the trial raise of 2026-12-16 left failing.** On a throwaway branch, since deleted,
  the engine's mark was 6: the two queue indexes and the fence in its revision 0, the catalog
  registered, `downgrade` taught `to=5`, and nothing else of batch 4. The whole suite ran on
  SQLite. The files that failed, and five more that depend on the layout, ran again on SQLite
  and Postgres 16 once batch 3 was finished. `-m older`, the browser tests and the whole suite
  on Postgres did not run at `/6`, so this list can grow. Each group has one cause:

| Cause | What fails | Who changes it |
|---|---|---|
| This release's mark, pinned on purpose | `test_migrate.py::test_the_marks_for_this_release`, `test_schema_baseline.py::test_the_mark_names_each_store_and_this_release` | Batch 4, by hand |
| No `tests/pins/mendari-engine-6.json` | `test_writer_pin.py` (6 tests), `test_recovery_inventory.py` (3), `test_layout_bridge.py::test_each_historical_layout_matches_its_own_catalog_before_a_named_upgrade[engine-6]`, `test_contract_history.py::test_the_local_candidate_is_a_separate_producer`, `test_api_compatibility.py::test_this_tree_against_the_release_has_only_reviewed_differences` | Batch 4 writes the pin |
| No stored contract for `/6` | `test_stored_contracts.py` (35 cases) | Batch 4 |
| No pin or stored contract, so a pytest session that a test starts ends with an error | `test_isolation.py::test_the_tests_reach_nothing_the_shell_names`, `test_suite_parts.py::test_a_run_in_parts_collects_its_part_and_nothing_else`, `test_supply_chain.py::test_the_suite_stops_on_a_postgres_other_than_the_one_the_installs_ship`, `test_vercel.py::test_the_tests_never_reach_a_database_the_shell_exports`, two in `test_mutation_score.py` | Nobody: they pass once batch 4 writes both |
| The lifetime inventory has not reviewed the `/6` layout | `test_data_lifetime*.py` (9 files, 246 cases) | Batch 4, a review of `data_lifetime.py` and not a number |
| Frozen rows that hold `writer` 5 | `test_audit_store_rows.py::test_every_site_writes_what_it_wrote_before_batch_4`, `test_store_rows.py::test_every_site_matches_the_previous_writer_with_reviewed_sources`, `test_e7_row_trial.py::test_chain_rows_and_public_statements` | Batch 5: compare all but `writer`, or record the rows again |
| A test adds the two indexes to a current store, as revision 1 | `test_queue_pages.py` (3 tests), `test_queue_layout_postgres.py` (3), `test_queue_layout_trial.py`, `test_layout_manifests.py` (3), `test_layout_hook.py` (16), `test_previous_suite.py::test_a_template_requires_the_releases_own_hook`, `test_later_mark.py` (4) | Batch 5: start from a `/5` store made at revision 1, or go with revision 1 |
| The E6 fixture tools are for `/5` at revisions 0 and 1 | `e6_fixture_observer.py` (`WRITERS`), `test_e6_fixture_inventory.py`, `test_e6_fixture_observer.py`, `test_e6_prepared_fixtures.py` | Batch 5: retire them with revision 1, or keep them on a 0.5.2 tree |
| A queue page now takes the indexed read | `test_queue_read_evidence.py::test_only_gets_count_even_when_evidence_and_setup_cost_more_than_requests` (its clock charges only the read a store without the indexes makes) | Batch 5 |
| `mendari-engine/6` stands for an unknown mark | `test_next_layout.py::test_a_changed_template_is_refused_before_the_first_open` | Batch 5: name a mark past this release's |
| Not seen at either mark | `test_dco.py`, `test_bench_mounted.py`, `test_e7_mixed.py`, `test_e7_soak_driver.py`, `test_mixed_runner.py` (1): they run `git` without the shell's `PATH`, and that Mac's `/usr/bin/git` exits 69 | Run them where `git` works |

  `test_later_mark.py`'s server and hosted starts pass at `/6`, against a fictional `/7`: no
  start migrates. The trial also found one fault in the product, fixed before any raise: a
  registry could not be made, migrated or signed beside an engine at any mark but `/5`
  (`core/log/identity.py`).
- **Proof:** `pytest -m older -rs` on Postgres 16 and 18, direct and pooled, every skip
  explained.
- **What batch 5 did, but the site** (the site's rows are another branch's):
  - **The layout run** (`scripts/check_layout_suite.py`, `layout_hook.py`, the cohorts, CI
    `layout-run`): modes `ordinary` and `0`. The hook's revision 1 is now the `/5` catalog at its
    revision 1 (this release's statements, the fence at 5), which only 0.5.2's own suite and
    `scripts/check_previous_layout.py` use; `check_coverage` keeps mode `1` for that run alone.
  - **Frozen rows** (`test_audit_store_rows.py`, `test_store_rows.py`, `test_e7_row_trial.py`)
    are compared with the references `/5` wrote, which stay as they are, but for what `/6`
    changes: `writer`, the record's two keys, and the digests and hashes that follow from them
    (`tests/support/rows_at_six.py`, which checks each key's value before it takes it out).
  - **Queue and later-mark tests** start from a store this release made and took back to `/5`
    (`queue_layout.five`), and the later mark is a fictional `/7` against `/6`.
  - **The E6 fixture tools are retired:** the observer, its runner, the prepared templates, the
    inventory script and their three test files. The 0.5.2 tag keeps them for its two layouts.
    The reviewed list (`tests/support/e6_fixture_inventory.py`) stays: the layout hook reads it
    and `test_previous_layout.py` names its nodes.
  - **The engine-six bench measures at `/6`:** a `/6` record is written by this release's
    writer, the decision's member passed as its own `replay`, and a `/5` one as `/5` wrote it, as
    a migrated store keeps its earlier rows. Its `indexes` and `rates` stages are retired: they
    compared stores without the queue indexes, which `/6` has no layout for its writer to write.
    Their figures, the run's evidence (sha256 `85abcc14...`) and the owner's decision of
    2026-12-17 are batch 0's, above; the plan's table keeps their rows and the tool holds the
    others. `bench_chain.py --queue-indexes` now only counts the entries of indexes every
    database holds.
  - **Three opening rows of `tests/baselines/lock_rows.json` rose,** each a catalog read of the
    two indexes, or of the `/5` catalog a migration to `/6` finds: measured test by test on main
    and here, written in `tests/baselines/README.md`.
  - **`test_bench_mounted.py` was not `git`'s** (the table above): on main it passes on this
    Mac, and its three failures and five errors here were `tests/support/data_inventory.py`'s
    `MARKS`, which held the engine at `/5`. It now names `/6`, whose pin holds the same columns.
  - **Proof, 2026-12-17:** `pytest -m older -rs`, direct and through PgBouncer, 76 passed and 6
    skipped on Mendari's Postgres 16.16 test server and on a disposable Postgres 18.7 (its own
    PgBouncer; `pg_dump` and `pg_restore` 18 run inside its container, the Mac's client being
    16). The skips, two of each: the registry's fence (0.5.2 writes this tree's registry mark),
    and the two sharing cases of `test_older_releases.py` (0.5.2 writes `/5`). The whole suite on
    Postgres 16, direct and pooled, under `MENDARI_LOCK_RATCHET=check`: every lock figure holds.
  - **The signed return's proof**
    (`test_previous_layout.py::test_the_signed_return_is_bound_to_the_release_and_current_writer_marks`).
    Its saved proof is bound to 0.5.2 and the marks `/5` and `/4`, and batch 7's signed
    rehearsal is the one that can replace it (`e6-previous-suite.md`). It failed here from the
    raise on, which would have kept batches 4 and 5 from `main` (section 8: they reach it before
    batch 7). It now refuses new writer marks at the commit that makes them a release: one whose
    `__version__` is not the release's (it stays `0.5.2` until batch 7's release commit), with
    the same message, and its three other cases hold the rule's edges. Until that commit the
    saved proof is still held to 0.5.2's tag, commit, image and marks.

- **The site's part, section 6** (`deploy/site/mendari-site`, `deploy/site/upgrade.py`, tests
  first in `tests/test_site_cutover.py`, 2026-12-17). Stand-in images of 0.5.2 (writer 5.4) and
  the next release (writer 6.4), 5.0 to 6.0 and 5.4 to 6.4. Before the fix the new tests gave
  31 failed, 96 passed; after it the file and `test_site_upgrade.py` give 190 passed, 1 skipped.
  - **The guards of a change of mark** are the retry cutover's, at section 6's places: a resume
    with a recorded backup refuses a running writer or a client before any stop and stops nothing
    again; the stopped trail is verified; nothing may be connected after the dump or after the
    image is recorded.
  - **The stale backup.** A resume that finds the old marks of a change of mark takes a new
    stopped backup. `upgrade.py renew` verifies the pending record against the old backup, keeps
    its `prior`, writes the note and then the pending record, and leaves the old dump in place.
    A cut between the two is accepted by the next resume, which restores the old note and renews
    again. A same-mark retry cut and a store that already moved keep their backup.
  - **Each row of the table** has a case. Two choices made there: a check for forks that fails
    once writers are stopped counts as a trail that does not verify (the jobs' `forks` exits 1
    both for a fork and for a database it could not read, and staying stopped is the safer
    reading); and when the probe of the old image itself fails, the message is the probe's own,
    which says nothing was switched.
  - `test_site_upgrade.py`: the lost reply at the old marks and the repaired note publication now
    resume on a renewed record; the lost reply runs for 5.3 to 5.4, 5.0 to 6.0 and 5.4 to 6.4.
    The install guide and `docs/operations/upgrades.md` no longer say a resume keeps its dump.
  - **Review of the site's part, 2026-12-17.** A resume refused for a writer or a client at
    the new marks (or the engine's alone) gave the old marks' advice ("Nothing was migrated", a
    new backup), both false once a store moved: `across_advice` now names the backup the upgrade
    keeps, a case for each refusal first failing. The install guide said a same-mark retry
    cutover takes a new backup; it keeps it. A superseded dump stays in `backups/` only until
    the daily jobs prune it after `BACKUP_KEEP_DAYS`, which the guide, the upgrade page and the
    renew message now say. The window a writer that came and went can use starts at
    `upgrade-backup`'s check, not at 988 (above). The stopped trail's report is printed when it
    fails.
  - The real-Docker site E2E and the rehearsal did not run: batch 7 rehearses section 6 with
    published images by digest.

### Batch 6. The corpus, still a candidate
- **Tests first:** `tests/test_replay_corpus.py` refuses an edited, missing or extra file, a
  change to a set in the previous tag, and any same-profile policy change.
- **Files:** `scripts/replay_corpus.py`, `tests/vectors/replay/candidate/`, CI job
  `policy-replay`. Records come from a built wheel writing through the real store in `hash`
  mode, for both profiles and seeds 0 and 2, with both omission codes. The set stays in
  `candidate/`, unfrozen. `0.5.2/` stays as the legacy set.
- CI refuses **every** policy difference. Build A40's changelog-entry parser with the first
  policy revision that needs it.
- **Proof:** made again byte for byte on 3.11, 3.12 and 3.13.
- **What batch 6 did, 2026-12-18:**
  - **The writer** (`scripts/replay_corpus_writer.py`) runs in an environment that holds one
    wheel and the locked dependencies, each by the lock's hash. It refuses to run from a source
    tree. The wheel's own engine decides each case into a SQLite file in `hash` mode, with fixed
    ids, time and latency, and each record is read from its row, matched with the digest its
    event chained. The store must verify, and its own scan must replay every record but the two
    omissions.
  - **The set:** 693 records for each profile, 1,386 in all: the demo's 600 cases, the trial's 4
    under each of two seeds, and 85 fixtures. 1,374 replay `same`, 8 `no_policy`, 4
    `unavailable`. The files are 4.9 MB; they were 2.5 MB of projected members.
  - **What the fixtures hold:** every reason code, stop cause, cap, effect, refusal, failure
    category, risk level and omission code the member's format has, read from the format's own
    lists by the test. Each stop is in some record the only one, and others sit at a threshold's
    edge or hold several at once. The script names each fixture's outcome and codes, from the
    specification, and refuses a wheel that decided one otherwise.
  - **What that proves:** 34 edits that loosen one condition of the policy each fail on a named
    fixture (`LOOSER` in the test). The review found the first 9 fixtures let five such edits
    pass. The set is a sample all the same: a change only a combination outside it would meet
    passes, and so does a reason reworded with its code unchanged. Two parts of the format are
    not in it, since neither changes how a decision is judged: a risk approval read again while
    the decision was recorded (`stored`), and a decision made again under a stop that moved. No
    stop can be added to `0.6.0/` once it is released.
  - **`--check`:** index, files and inventory, privacy, each set against its expected results,
    the frozen sets against the previous release tag, and every record replayed two ways: whole,
    and its member through the installed command. A change to what the policy decides on any of these records fails.
  - **The previous tag** is read from git. v0.5.2 froze a legacy set named `0.5.1/`, which `main`
    replaced by `0.5.2/` when the pin moved. That one set of that one tag is listed as retired,
    with its reason. So the rule first holds a set at the tag of 0.6.0. Until then the
    observation and the pinned index hold `0.5.2/`, which this batch leaves unchanged.
  - **For batch 7:** update the version, build the wheel, then
    `replay_corpus.py --make 0.6.0 --wheel W --sha256 D --python 3.11 --python 3.12`. It replaces
    `candidate/` with the frozen `0.6.0/` and prints the index's digest for `INDEX_SHA256`.
    Nothing else of the corpus, its README, its tests or CI needs an edit: CI's
    `--compare current` is then that set, until a change to the records calls for a new
    `candidate/`. If the release commit changes after that, run it again with the new wheel: it
    is refused only once the tag `v0.6.0` exists, or in a clone with no release tags.
  - **For batch 8:** `replay_corpus.py --compare 0.6.0 --wheel W --sha256 D --python 3.11
    --python 3.12 --python 3.13`, with the published wheel. Another digest is refused before
    anything is installed, and one other byte fails.
  - **Rehearsed** in a scratch clone at version 0.6.0: made, made again to the same bytes,
    checked, then refused past a tag `v0.6.0`; then a new `candidate/` made beside the frozen
    `0.6.0/`, checked and compared. The test file passed in both states (87 passed). In an
    earlier copy a wheel with one reason's wording changed was refused (`not what the wheel
    writes`).
  - **Proof:** `--compare candidate` with 3.11, 3.12 and 3.13 gives the same 8 files on macOS
    arm64 (29 s) and on Linux x86-64. `--check` passes on 3.11 and 3.13 under seeds 0 and 2.
  - **CI's `policy-replay`** builds the wheel and compares on each Python's seed 0 job, and
    fetches the tags. On this Mac the check takes 6 s, and the corpus's test file 43 s of the
    job's tests.
  - **Not changed:** `mendari audit replay --records` reads one member a line, as its page says,
    so the check gives it the records' members.

### Batch 7. Site rehearsal, gates and release
- **The signed return's proof** (`tests/test_previous_layout.py`, which refuses the release
  commit of new marks without it since batch 5): bound again to this release's writer marks by
  the signed migration, refusal and restore below, before the version becomes 0.6.0.
- **Rehearse** 0.5.2 by digest to the local image in `tests/test_upgrade_rehearsal.py`: each
  row of section 6, the stale backup, plain rollback refused with nothing changed, restore,
  restore refused on a signed registry, forward repair. Its "Nothing needed migrating" case
  and two-way switch are replaced.
- **Rehearse erasure:** upgrade, decide, erase an input and a note that predate the backup,
  restore. The command the script prints, run with the newer image, names both erasures.
  Repeat them, and the trail verifies. Then `forget` the kept database and check when the
  old dump expires.
- **Files:** the operator's guides and runbook, `docs/spec/log.md`,
  `docs/deploying-with-phi.md`, `deploy/kubernetes/migrate.yaml`, `CLAUDE.md`.
- **Mutation:** a fresh run. `replay_wire.py` loses its list and gains a pattern, held by
  `tests/test_gate_constants.py`. Put no policy logic in the wiring, which mutmut does not
  measure. **Coverage:** floors only rise.
- **Release commit:** the version becomes 0.6.0, and the corpus is made again from that
  commit's wheel and moved to `tests/vectors/replay/0.6.0/`, frozen. Nothing else changes.
- **Publish** 0.6.0, then rehearse both signed images by digest. No production deployment.

**Results (18 December 2026).** Everything above is done except the mutation run and the coverage
floors, which CI's jobs run, the release commit and publishing.
- **Rehearsed for real** on this Mac's Docker, `linux/arm64`: the published 0.5.2 image by digest
  to a local build of this tree. All eight cases of `tests/test_upgrade_rehearsal.py` and
  `tests/test_site_e2e.py` passed in one command: 14 refusals and lost replies, 14 cuts, the
  restore with both erasures found and made again, and the forward repair. The services were down
  40 seconds for the upgrade (its start refused and made again), 51 for the restore and 4 for the
  repair, on a site of a few dozen events: these are not figures for a real one. Each scan found
  only `legacy` and `same`. Cosign 3.1.6 verified the
  signature and the provenance of 0.5.2's index. It ran from Sigstore's own image by digest, since
  it is not installed here. The candidate is signed by nobody: both images signed is step 10
  below.
- **Rehearsed again after the review,** the upgrade's file alone, its eight cases passing: 16
  refusals and lost replies. The two added are the last guard of section 6's first table, which
  only stand-in images had met: a mark that moved as the image was recorded, and a client connected after the
  check before the migration. Both leave the image recorded, the upgrade pending and its backup
  kept.
- **The upgrade did what section 6 says at each stop.** The way back had two faults, fixed test
  first:
  - The export that a restore has the operator read named an erased note's decision and not the
    note, so `mendari notes erase --id` had no id to take. `note.erased` is now exported with its
    `note_id` (`tests/test_notes.py`).
  - Section 6 says the old dump keeps erased data until it expires, and the upgrade's own backup
    never expires by age (`prune` in `deploy/site/jobs.sh` keeps it until another stopped upgrade
    backup). The script said neither that nor, before it asked, that erased data comes back. It
    now says both (`tests/test_deploy.py`), as do the guides.
- **The signed return's proof cannot name the release commit.** The squash merge and the version
  change both make another commit. So it is bound to what migrates, recognises and fences a store
  (the `SOURCES` of `tests/support/signed_crossing.py`, by digest) and to both pairs of marks, and
  records the commit it was made at. `tests/test_previous_layout.py` refuses the release's version
  without it, or once one of those files has changed. The first list left out the engine's hook,
  the mark its rows name and the command that was run. The test now reads the code for what the
  list must hold, and the proof was made again.
- **"Nothing else changes" in the release commit is wrong.** A trial with the version set to 0.6.0
  in a scratch clone, over the 2,890 tests of the files that read the version, a release or the
  changelog, failed ten. Two lacked the proof above, which was not saved yet, and three the corpus.
  The other five are steps 3 to 5 below. After the review steps 1 to 6 were done in a scratch
  clone of this branch with batch 6's and `main`, and the tests of every file that names a version,
  a release, the changelog or a compose file gave 4,307 passed and 442 skipped at 0.6.0.
  `check_contracts.py` passed. The whole suite at 0.6.0 is step 7's.

#### What remains, in order

Taken from `.github/workflows/release.yml`, `scripts/check_release.py`, `CONTRIBUTING.md`,
[Verifying a release](../../docs/operations/verifying-a-release.md),
[the contracts' README](../../tests/contracts/README.md) and the trial above.

Before the release commit:

0. Merge batches 6 and 7 with CI green, the jobs `mutation`, `coverage`, `older-releases`,
   `postgres-hosted`, `policy-replay` and `log-verifiers` included. Confirm that production is
   still held where it is: a merge deploys the Hub, not the engine.
   If a merge changed a file in `SOURCES` (`tests/support/signed_crossing.py`; `cli.py` is one),
   write the proof again from a clean checkout:
   `MENDARI_SITE_E2E=1 MENDARI_SIGNED_CROSSING=write uv run pytest -n0 -p no:cacheprovider
   tests/test_upgrade_rehearsal.py -k signed_release_across_the_mark`.

The release commit:

1. The version, in each place `check_release.py version` compares: `pyproject.toml`,
   `src/mendari/__init__.py`, `uv.lock` and the `mendari-engine:` tags of `docker-compose.yml`.
   In `uv.lock` only the version line of `mendari` changes: write it by hand or with CI's uv
   (0.13.6), then run `uv sync --locked`. An older uv, such as this Mac's 0.9.2, rewrites other
   lines of the file.
2. `CHANGELOG.md`: `## Unreleased` takes the name `## 0.6.0`, the newest section.
3. The documents that name the release to use: the six `mendari-hq/mendari@v…` of
   `docs/guides/evaluate-in-ci.md` (two tests of `tests/test_ci_scaffold.py` hold them), the
   status line of `README.md`, the image of `deploy/README.md` and of
   `docs/guides/install-at-your-site.md`. In `docs/operations/upgrades.md` the baseline stays
   0.5.2 until batch 8.
4. `tests/test_terminology.py`: a `"0.6.0"` entry in `PINNED`, with the fingerprints its failure
   prints, once the diff of the fixed resources shows the version alone.
5. The reviewed differences from 0.5.2 (`scripts/check_contracts.py`, `BASELINES`): the stored
   record names the version, so `tests/contracts/engine-6-record.json` and its pinned digest
   change, and the registry's publication row changes as it did for 0.5.2, in a file of its own
   (`publication-0.6.0.json`; commit `69f226b9` made the last one).
   `uv run --frozen python scripts/check_contracts.py` must pass.
6. The corpus, made again from this commit's wheel and moved to `tests/vectors/replay/0.6.0/`,
   frozen, with its `INDEX_SHA256` (batch 6's command and README).
7. `uv run python scripts/check_release.py version v0.6.0`, the whole suite, and CI green on the
   merged commit.

Publication, by hand, each step the owner's to start or approve:

8. Tag the release commit `v0.6.0` (annotated) and push the tag, which starts nothing. Run
   `release` from the tag with publish off and read it.
9. Run it again from the tag with publish on, target `pypi`. Approve the environment `ghcr` first
   (the images are pushed, signed and attested), then `pypi`. `verify-release` ends the run. If a
   job fails, use **Re-run failed jobs**, within seven days, never **Re-run all jobs** once a
   publishing job has passed.
10. From `verify-release`, write down the engine image's index digest. On the checkout of the tag,
    with cosign and Docker, rehearse both signed images:
    `MENDARI_SITE_E2E=1 MENDARI_REHEARSAL_DIGEST="$ENGINE_INDEX" uv run pytest
    tests/test_upgrade_rehearsal.py -n0 -p no:cacheprovider`. Do this before the pin moves.
    Check the release from a clean clone too: `python3 scripts/verify_release.py --version 0.6.0
    --require-signatures --expected-commit <sha>`.
11. Write the digest into the deployment examples that name one. No production deployment: it is
    the owner's, with a verified backup, after this.
12. Batch 8, before other work merges: until the pin moves, a change on `main` to a file in
    `SOURCES` needs the proof of step 0 again. Moving the pin to 0.6.0 makes the marks equal again, so
    `tests/test_upgrade_rehearsal.py`, `tests/test_older_digest.py`,
    `tests/test_layout_releases.py` and `tests/test_retry_predecessor.py` are rewritten with it,
    and 0.6.0 needs its own `released-0.6.0/` evidence. Done on 2026-12-19 but for what the
    publication gives ([what is left to fill](#what-only-the-publication-gives)). That change merges
    only after steps 9 and 10.

**TestPyPI is left out above, and is the owner's to add.** The head of `release.yml` asks for a
rehearsal there first, from a pre-release tag. Only 0.1.0 had one (`v0.1.0rc1`). Every release
since went from step 8 to step 9. If it is wanted, there are two ways:

- **From the release's own tag,** between steps 8 and 9: run `release` from `v0.6.0` with publish
  on, target `testpypi`, and approve the environment `testpypi`. It needs no other commit. This is
  read from the workflow and was never run from a release's tag. TestPyPI keeps that 0.6.0 for
  good, so a 0.6.0 made again from another commit could not be rehearsed there a second time.
- **From a pre-release tag,** after step 6 and before step 7's merge, so that what it finds can
  still change the release commit. The run's first job is the whole suite at the tag, so the
  version must be `0.6.0rc1` everywhere the tests look. On a branch made from the release commit
  and never merged, as for `v0.1.0rc1`: step 1 and the six lines of `evaluate-in-ci.md` at
  `0.6.0rc1`, a `"0.6.0rc1"` entry in `PINNED`, step 5's two files at `0.6.0rc1`, and step 6's
  set. `CHANGELOG.md` keeps `## 0.6.0`. Then check `check_release.py version v0.6.0rc1`, tag that
  commit, push the tag and run `release` from it with target `testpypi`.
  **This cannot be done today:** `scripts/replay_corpus.py` (batch 6) takes versions of three
  numbers only, so it refuses the wheel of a pre-release. With that one pattern
  widened in a scratch clone, the rest of this recipe held: the same files gave 4,298 passed and
  442 skipped at `0.6.0rc1`.

### Batch 8. Close requirement 7
- Make the corpus again from the **published** wheel, by digest, and require the same bytes
  as the frozen set. If they differ, requirement 7 stays open.
- Move the predecessor pin to 0.6.0. Marks are equal again and the sharing cases return.
- **Test first:** `tests/test_older_replay.py` (`-m older`), on SQLite and Postgres:
  - the published wheel decides the demo and fixture cases and this tree scans them with
    `--candidate`: every decision scanned, none `unavailable` or `invalid`, no policy
    change, exit 0;
  - this tree writes, under a later version, and the published 0.6.0 scans those records and
    reports none `unsupported`.
- **Control:** a policy altered in the test names exactly the affected decisions and exits 1.
- Then update row 7, and row 8's migration and restore item.

#### What was done, 2026-12-19

From the tag `v0.6.0` (`05a796d2`), before its publication, with the wheel built from the tag as the
release builds it:

- **The pin** is 0.6.0 (`tests/support/older.py`), alone, and so are the contract baseline
  (`scripts/check_contracts.py`, `tests/contracts/releases/0.6.0/`), the provenance check and the
  previous suite's proof.
- **The marks are equal again.** The sharing cases run and the fence cases are skipped.
  `tests/test_upgrade_rehearsal.py` goes to this tree and back with the work of both, and is cut at each durable step.
- **`/5` stays tested without 0.5.2.** Stores made at `/5`, at each of its two layouts, are
  migrated by this tree (`tests/test_layout_manifests.py`, `tests/test_site_upgrade.py`), and by
  0.6.0 and by this tree to the same store (`tests/test_layout_releases.py`). Production writes
  `/5` until it is converted.
- **What proved the crossing is evidence now:** `e6-trials/released-0.5.2/signed-crossing.json` and
  the rehearsal at the tag `v0.6.0`.
- **`tests/test_older_replay.py`** holds the two tests above and the control. It leaves out two
  fixtures, `omitted-bounds` and `omitted-no-basis`: they are the two reasons a record
  keeps no facts, so `unavailable` is the right answer to each, and the corpus holds them.
- **The rerun rules of 0.5.2 are removed** and 0.6.0 has none
  ([the previous suite](e6-previous-suite.md#no-test-of-060-is-run-again)).

#### What only the publication gives

`git grep -n FILL-0.6.0-` finds each place in a file. Nothing in them was guessed, and while one
stands the tests that read it fail. First fetch the two public documents:

```sh
curl -fsS https://pypi.org/pypi/mendari/0.6.0/json -o pypi.json
curl -fsS -H 'Accept: application/vnd.pypi.integrity.v1+json' -o provenance.json \
  https://pypi.org/integrity/mendari/0.6.0/mendari-0.6.0-py3-none-any.whl/provenance
jq '.urls[] | select(.packagetype == "bdist_wheel") | .url, .digests.sha256, .upload_time_iso_8601' pypi.json
```

| Place | Where | What gives it |
|---|---|---|
| `WHEEL-URL`, `WHEEL-SHA256`, `WHEEL-UPLOADED` | `tests/support/older.py` and `tests/contracts/releases/0.6.0/index.json` | the three lines `jq` prints, in order |
| `PIN-SHA256` | `scripts/contract_snapshot.py` | after the three above: the command below the table |
| `INDEX-SHA256` | `scripts/check_contracts.py` | after the three above: `shasum -a 256 tests/contracts/releases/0.6.0/index.json` |
| `tests/contracts/releases/0.6.0/provenance/wheel.json` (missing) | the file itself | `provenance.json`, copied byte for byte |
| `PROVENANCE-SHA256` | `scripts/check_provenance.py` | `shasum -a 256` of that file |
| `ENGINE-INDEX-DIGEST` | `scripts/check_provenance.py`, `sha256:` included | the engine index digest the job `verify-release` prints (release run 50477987587) |
| `e6-trials/candidate-0.6.0/postgres-{ordinary,0}.json`, `e6-trials/released-0.6.0/{skips,signed-layout}.json` (missing) | the files | [the previous suite's page](e6-previous-suite.md#version-060), one command each |

```sh
uv run --frozen python - <<'PY'
import dataclasses, hashlib, json
from tests.support.older import LATEST
text = json.dumps(dataclasses.asdict(LATEST), sort_keys=True, indent=2) + "\n"
print(hashlib.sha256(text.encode()).hexdigest())
PY
```

Then check it against the published release:

```sh
uv run --frozen python scripts/check_contracts.py
uv run --frozen python scripts/check_provenance.py   # with cosign
uv run --frozen python scripts/replay_corpus.py --compare 0.6.0 --wheel WHEEL --sha256 DIGEST \
  --python 3.11 --python 3.12 --python 3.13          # the wheel PyPI serves: the frozen bytes
uv run --frozen pytest -m older -rs                  # on SQLite, Postgres and the pooler
```

#### The words for rows 7 and 8 then

Use each once what it says has happened, and not before.

- **Row 7**, when the corpus was made again and `tests/test_older_replay.py` passed, both with the
  published wheel. In "Held by", "as the wheel built from 0.6.0's tagged source wrote them"
  becomes "and the wheel PyPI serves for 0.6.0 writes them again to the same bytes", and "0.6.0's
  wheel decides" becomes "0.6.0's published wheel decides". "Still to hold" becomes empty, and
  `STILL_TO_HOLD` in `tests/test_engineering_standard.py` goes down by one. That records made
  before 0.6.0 are `legacy` goes to the end of "Held by".
- **Row 8, the previous suite**, when one dispatch on 0.6.0 passed. Add to "Held by": "0.6.0's
  whole default suite passed on the catalog this tree makes, on SQLite and on the paired
  databases, twice each and in one attempt, every launch accounted for by what its processes
  reported or executed, and `verify` accepted it (run RUN, `notes/plans/e6-previous-suite.md`)."
  Keep the sentence that says who made a store is not checked for 0.6.0: it holds until the
  template is another layout than the release's own.
  Take the sentences on that proof out of "Still to hold".
- **Row 8, the published facts**, when the places above are filled and the job `older-releases`
  passed. Take the first sentence out of "Still to hold", and add to "Held by": "The signed 0.6.0
  image restored both stores into fresh databases and refused a catalog it does not know
  (`tests/test_previous_layout.py`)."
- **Row 8, the crossing**, when step 10 passed from the tag with the published digest. "was migrated
  by a local build of this tree on arm64" becomes "was migrated by the signed 0.6.0 image on
  ARCHITECTURE", and the last sentence of "Still to hold" goes. When nothing is left there,
  `STILL_TO_HOLD` goes down by one again.

## 9. Left out

- **Scanning a store before it migrates.** At this upgrade every row is `legacy`. Add it
  with the next raise of the mark.
- **Every guard of the retry cutover.** Only section 6's are needed. The durable intent
  before the first stop is not: a cut there leaves `/5` with the old image.
- **Recording the chain's head in the upgrade record.** A new backup does more.
- **Fencing the retry writes no chain carries.** A `writer` column and `BEFORE INSERT OR UPDATE`
  triggers on the idempotency keys and their parts, the uploads and their parts, the job claims
  and the registry's key table, with `_LOCKED_TABLE` in `core/db.py` learning that trigger form.
  Its gates are the lock ratchet, the round-trip baselines and `bench_chain --check` through
  PgBouncer. It is for the mark after `/6`, because it changes tables batch 4 does not.

## 10. A40's gates today

| Gate | State |
|---|---|
| Layout recognition, the census before DDL, the predecessor's fixture hook | Met, in 0.5.2 |
| Activation controller | Its code shipped in 0.5.2 with no deployment adapter |
| Predecessor's suite on the expanded catalog | Met for `/5` revision 1 (the queue indexes), in-process opens checked; child processes without reports accepted by declared reason (run 50170957509, `e6-previous-suite.md`, "The passing run") |
| Offline evaluator, capture, scan | Met, in memory only |
| Member stored | Batch 4 |
| Corpus of an emitting release | Batch 6 makes it (done, as a candidate), 7 freezes it, 8 checks it |
| Stored decisions compared across releases | Batch 8: built, run with the tag's wheel, not yet with the published one |
| Upgrade, cuts and repair across a mark | Batches 5 and 7 |
| Hosted activation | Not approved. The owner's |

A40 asks for a durable stop, a verified backup, a dry run and an explicit step before the
first `/6` writer. On one machine `mendari-site upgrade` supplies these once section 6 is
built. The A40 note says so, and says hosted activation stays blocked.

## 11. Risks

- **A merge reaches production.** Project notes record that merges deployed the hosted
  engine, and `vercel.json` turns deployments off only for Dependabot's branches. After
  batch 2 a merge of `/6` could not migrate production but would leave it read-only.
  **Batches 4 and 5 do not merge until the owner has held production at a named commit that
  writes `/5`.** A version does not name it: `main` says 0.5.2 past the tag.
- **Decisions silently stored without a member.** Held by the pattern's test, the counter by
  cause, the share shown to operators and batch 8.
- **Records or indexes slow writes and reads.** Section 5's gates, set before the writer.
- **The member carries something it should not.** Batch 1 for readers, batch 4's blocking
  test for the writer.

## Done when

Every new decision has a member or a counted omission. 0.5.2 is fenced. Outcomes, answers
and round trips are unchanged. The published wheel makes the frozen corpus again. Each cut
has been rehearsed with published images. The next tree has replayed decisions the published
0.6.0 stored, and 0.6.0 has read the next tree's.

## Review findings and what became of each

Each was checked against the code at `78c3653d`. "Probe" is a short read-only run of capture
and the reader in memory.

### Order, failure and recovery

| # | Finding | Checked | Disposition |
|---|---|---|---|
| 1 | High. A resumed upgrade can keep a stale backup | True by reading the script: `mendari-site:790-795`, `947`, `956`, `988` and `1010-1014` are guarded for a retry cutover only | **Accepted,** with another remedy for the writer that exited. A new backup replaces comparing chain heads, which would miss writes that are not chained. Section 6, batches 5 and 7 |
| 2 | High. A fixed list of engine versions breaks a shared mark | True. Probe: 0.6.1 reads `unsupported`, and a bumped writer stores `bounds` | **Accepted.** The list goes. Section 2, batches 1 and 8 |
| 3 | Medium. The frozen corpus would not come from the release | True. Nothing compared it with the published wheel | **Accepted,** except the `.dev` version. The site's check takes three numbers only (`mendari-site:266-268`), so no such build could be rehearsed. `0.5.2` already tells a development member from a released one. Batches 6 to 8 |
| 4 | Medium. An intact record past the reader's limits reads `invalid` | True. Probe: 1,000,001 zeros, 2,003,234 bytes. The same for a lone surrogate by a direct store call | **Accepted.** Evidence `envelope`, counted at write time. Section 2 |
| 5 | Medium. The scan exits 2 for good after the upgrade | True: `core/replay.py:50-56` | **Accepted.** Section 7. The default exit stays, as A40 sets it |
| 6 | Medium. A failed trail check leaves the site down with nothing pending | True: `mendari-site:958-961` has no restart | **Accepted.** Section 6's table |
| 7 | Medium. The idle check already runs before the dump | True: `jobs.sh:668-691` | **Accepted.** The text is corrected and the unknown is gone |
| 8 | Low. A third reader bypasses the shared one | True: `_improvement.py:463`. It must keep the keys | **Accepted,** with a lasting list as a test. Section 3 |
| 9 | Low. Batch 2's list of tests is wrong | True: `test_migrate.py:655` starts no server, and the layout bridge, settings and Vercel cases were missing | **Accepted.** Batch 2, and previews in section 4 |

### Privacy and cost

| # | Finding | Checked | Disposition |
|---|---|---|---|
| 10 | High. The benchmark cannot catch capture's processor time | True: 0 ms is reported, never held | **Accepted.** Section 5 |
| 11 | High. Reads of a larger record are not measured | True: `SELECT d.*` in locked sessions and the queue. The effect of Postgres's storage threshold is inferred, not measured | **Accepted** as measurements and limits. Narrower reads only where a limit is passed, to keep the change small |
| 12 | High. The byte bound would go untested and weaken a check | True: `test_lock_exemption_bounds.py:88-96` | **Accepted.** A constant of its own. Section 5 |
| 13 | High. The privacy test runs before anything writes a member | True | **Accepted.** Split between batches 1 and 4 |
| 14 | Medium. Exact scores can carry hidden digits and confirm a guess | True, with one correction: the row's `confidence` column already keeps that number unrounded, so the channel is wider, not new | **Accepted** as a documented limit and a question to the owner. Section 2 |
| 15 | Medium. `_improvement.py` again | As 8 | **Accepted** |
| 16 | Medium. A defect is counted as a limit | True: `replay_capture.py:427-431` | **Accepted.** Closed causes in telemetry. `engine_revision` is not one, since 2 removes it. Section 3 |
| 17 | Medium. A restore returns erased data | True. The script's last message and the runbook already say what to repeat | **Accepted.** Said before the choice, and rehearsed. Section 6, batch 7 |
| 18 | Low. The member holds no "opaque ids" | True: only the agent's digest | **Accepted.** Wording, and an assertion in batch 4 |
