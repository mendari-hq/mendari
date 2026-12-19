# Wave E5: the log, build plan

The plan for [ADR-0039](../../docs/decisions/ADR-0039-the-log.md) (Accepted), the specification
[`docs/spec/log.md`](../../docs/spec/log.md) and its vectors (`e5-log-vectors.md`). It covers
statement 6 of `docs/engineering-standard.md`. The record holds the decisions and their
reasons; this page holds the order of work, what each step touches, and what it must not
break. Revised after the two design reviews of 2026-12-08, and again after the focused re-check
of their fixes; accepted by the owner on 2026-12-09.

## What holds across every step

- **Tests first.** Each phase's first commit holds its tests, seen to fail. Nothing is marked
  `xfail` or skipped.
- **The specification leads.** A change of behaviour changes `docs/spec/log.md` and its
  vectors in the same commit; the second verifier follows from the page, never from the
  Python.
- **No decision changes.** The demo agent's evaluation stays at 326 of 600 automated. The log
  never gates a decision, and no read of the log is on a decision's path.
- **The chain's lock.** No site of `tests/baselines/lock_ratchet.json` rises and none is added:
  the answer's commitment is made before the lock, in `Prepared`; the integrator never takes
  the chain's lock on Postgres, and on SQLite only for its short write (ADR-0039 point 4).
  `tests/test_log_lock.py` holds it.
- **Round trips**, in the unit of `tests/baselines/round_trips.json` (every round trip of a
  request on Postgres, the pool's check, a `BEGIN` and a `COMMIT` included). The decision
  scenarios do not change: `decide/open/off/AUTO` stays 15 and `decide/signed-in/encrypt/AUTO`
  19, each 1 statement under the lock, and likewise every `decide*`, `review*`, `action*`,
  `hold*`, `start*` and `receipt*` scenario. The file gains `log.integrate` (3 estimated: the
  pool's check, the opening with its try-lock and reads, the write with its `COMMIT`; 0 under
  the chain's lock), `log.receipt` (a reader's) and `decide.prefer_wait` (the decision's, plus
  its wait's reads). `health/open/off` (7) and `health/signed-in/encrypt` (11) rise by the lag's
  read, or not where it joins a read already there. All recorded with
  `MENDARI_ROUND_TRIPS=update` and explained in the pull request.
- **Connections.** The integrator uses ADR-0038's `unchained` pool (2 at most, none while
  idle), one integration at a time in a process (and, through the try-lock, in a deployment);
  the budget of ADR-0038 point 5 does not change.
- **Imports.** `mendari.log_format` stands alone, as `mendari.release_format` does: the
  standard library and pyca/cryptography only, added to the import contract's
  `source_modules` (`pyproject.toml`).
- **Mutation.** `src/mendari/log_format.py` joins `[tool.mutmut]`'s `paths_to_mutate` with the
  gate code, and keeps the shape mutmut and the checks read (CLAUDE.md, "The gate code is
  measured by mutation"): its constants pinned by `tests/test_gate_constants.py`, every
  survivor killed or recorded in `tests/baselines/mutation.json`, the job's new time recorded
  in `tests/baselines/mutation_job.json`.
- **Dependencies.** None in `uv.lock`. `verifiers/log/` has its own `package-lock.json` with
  exact versions: the development tools (`typescript`, `@playwright/test`) and one runtime
  dependency, ML-DSA-65's `@noble/post-quantum` with the three packages it brings (phase 1b).
- **Telemetry.** No salt, nonce, key or entry reaches a log line, span, metric or error body;
  the canary test carries a salt and a nonce. Errors report codes and indices (spec §11).
- **Fuzzing (statement 12).** Every parser of untrusted input the log adds (canonical JSON,
  entries, notes, introductions, receipts, key sets, recalled lists, tiles) has a Hypothesis
  fuzzer, derandomized, its found inputs kept as a corpus (`tests/test_fuzz_log_parsers.py`).
- **Vocabulary and tree.** `tests/test_vocabulary.py` and `tests/test_public_tree.py` pass;
  `verifiers/` is added to the public tree's list.
- **Older releases.** `tests/support/older.py`'s `RELEASES` holds 0.4.0 and 0.4.1, and gained 0.4.2
  with 0.5.0's version bump, so `-m older` runs each against `mendari-engine/5`.

## Order

E5 needs E4's formats (merged in 0.4.0) and ADR-0038's `unchained` pool (in `core/db.py`). It
also needed E3's batches 3b and 3c (`notes/plans/e3-completion.md`; releases 0.4.1 and 0.4.2),
where the last sites left the chain's lock: both are on `main`, so no phase waits for E3. It
needs nothing of ADR-0038's batch 2b or ADR-0033's group commit: the integrator's link check
(ADR-0039 point 1) does not rest on the order of visibility; if either lands first, the `seq`
visibility test (phase 0) is run again on it before phase 2 merges, as a check of progress.

| Phase | Ships | Release (proposed; the owner approves each) | Mark |
|---|---|---|---|
| 0. Specification, vectors, `mendari/log_format.py`, the generator, the third-implementation check, the order trial | merges alone | any (no runtime path) | none |
| 1. The second verifier in TypeScript, CI's `log-verifiers`, the browser run | merges alone | any | none |
| 1b. The TypeScript verifier's ML-DSA-65 library: chosen, pinned, reviewed; its vectors run | merges alone, before any signer makes an ML-DSA-65 line | any | none |
| 2. The engine's log: migration, integrator, tiles, heads, key leaves, receipts, the answer's commitment, routes, lag | with 3, one pull request | 0.5.0 | `mendari-engine/5` |
| 3. The site's export and clients: `backups/log/`, `mendari log verify`, `mendari.client`'s last head and export check | with 2 | 0.5.0 | the same raise |
| 4. The registry's log: its tables, recalled set, hourly heads, `mendari.registry-keys/2`, the root introduction, the pull's checks | after 3 | 0.5.1 | `mendari-registry/4` |
| 5. The numbers, the trials, the standard's row | with 4 | 0.5.1 | none |
| 6. The hosted store: the object-store writer, the scheduled export, the hosted root entry | AWS S3 Object Lock selected 2026-12-12 | its own | none planned |

Phase 4 does not wait for 0.5.0 to be deployed: a 0.5.0 client ignores registry logs, the
registry requires no client to read one, and the client's check ships with the registry's log
in 0.5.1. Phase 6 is the only one that depends on the provider; until it ships, a hosted
deployment's heads stay in its database and its clients' export check (spec §10.3) reports
that it has no export to compare with.

## Phase 0: the specification first

**Files:**

- `docs/spec/log.md` (this record's), `mkdocs.yml` (the spec's nav entry);
- `src/mendari/log_format.py` (new): canonical JSON with lexemes (§3), `ms` (§7.1), entries
  (§5), the tree, proofs and their verification (§6), notes, verifier keys, trust entries,
  introductions and the entry in force (§7), tiles, entry and organization bundles (§8),
  receipts and the answer's view and commitment (§9), every algorithm of §10, errors as
  `LogRefused(code, at)`;
- `pyproject.toml` (`[tool.mutmut]`: the module), `tests/baselines/mutation.json`,
  `tests/test_gate_constants.py`;
- `scripts/log_vectors.py` (new, with `--check`) and `tests/vectors/log/*` (new);
- `notes/plans/e5-trials/` (throwaway): `sumdb_check.go` and its output, `order_trial.py`.

**Tests (first commit):**

- `tests/test_log_vectors.py`: every case of every file; a code of §11 with no negative case
  fails; `tree.json` against `tree-sumdb.json`.
- `tests/test_log_canonical.py`: `log_format`'s canonical JSON equals `core/canonical.py`'s
  over Hypothesis-made values (property), and over every record and payload the demo makes;
  lexemes Python never writes are kept verbatim.
- `tests/test_log_format.py`: the caps at their edges; every subject the code can make is at
  most 255 bytes (the registry's version subject, 192 at most, from `hub/registry.py`'s
  patterns; each engine subject form); the trust rule (every key signs, a line from an unknown
  key ignored, a failing line from a known key refused); introductions and the entry in force.
- `tests/test_fuzz_log_parsers.py`: the fuzzers.
- `tests/test_log_order.py` (Postgres and SQLite): eight writers chain for 10 s while a reader
  reads `seq > last` in a loop; no read ever sees a `seq` below one it saw before, and rolled
  back `seq`s never appear. On Postgres, straight and through `mendari-pgbouncer-test`. A check
  of progress: the link check keeps the log safe if it ever fails.

**Trial:** `order_trial.py` runs the same with a writer killed (`SIGKILL`) between its insert
and its commit, 1,000 times: the reader never sees its row and never sees a later one before
the lock passes on.

**Acceptance:** every vector passes; `--check` is clean; the Go cross-check agrees on every root
and proof; the order test passes on both databases 100 times in a row (`--count`), with the
load beside it; `log_format.py`'s mutants all killed or recorded.

## Phase 1: the second verifier

Written by an engineer who did not write phase 0, from `docs/spec/log.md` and the vectors
alone, with no access to `log_format.py` asked for or given in the brief.

**Files:** `verifiers/log/` (new): `package.json` (Node `24.x`, as the hub), `package-lock.json`,
`tsconfig.json`, `src/` (canonical JSON with its own lexeme-keeping parser, used only for an
answer's view and a payload's `org`; entries, tree, proofs, notes, keys, receipts, client
state, directory check), `src/cli.ts` (`verify-dir`, `verify-receipt`), `test/vectors.test.ts`
(`node --test`), `browser/index.html` and `test/browser.spec.ts` (Playwright, Chromium);
`.github/workflows/ci.yml` (job `log-verifiers`).

**Tests:**

- `verifiers/log/test/vectors.test.ts`: every case but `logs/` in the core run, `logs/` too.
- `verifiers/log/test/browser.spec.ts`: the compiled module in Chromium gives every case.
- `tests/test_log_verifiers_apart.py` (Python, structural): no file under `verifiers/log/`
  reads a path outside it but `tests/vectors/log/`, and none names `log_format`; no Python
  file imports from `verifiers/`.

**Acceptance:** both verifiers give every case, in Node and in Chromium; CI's
`log-verifiers` is required.

**Phase 1b:** a library for ML-DSA-65 in TypeScript, chosen against FIPS 204's known-answer
tests and the vectors, pinned exactly, reviewed. Built on 2026-12-10 with `@noble/post-quantum`
0.7.1, which has had no independent audit; every case runs, in Node and in Chromium. WebCrypto's
own ML-DSA-65 takes its place once Node calls it stable.

## Phase 2: the engine's log

**Files:**

- `core/audit/_schema.py`: `ENGINE_SCHEMA` 5, the tables (`log_leaves (leaf PRIMARY KEY, seq
  UNIQUE, org, org_prev, nonce)` with an index on `(org, leaf)`, key leaves with no `seq`;
  `log_tiles (level, idx, width, hashes)`, one row a tile, its partial forms overwritten in the
  write that widens it; `log_heads (size, time, root, note)` keyed by `(size, time)`),
  `LOG_ORIGIN`, the migration `_migrate` from 4 (tables, origin, bridge);
- `core/decision.py`: the salt drawn once per decision before `retried`, or taken from
  `Mendari-Answer-Salt`, and reused on every try and rebuild; `core/audit/_decisions.py`:
  `answer_sha256` in `Prepared` from the result's view and that salt (made before the lock);
  the salt returned with the result, never stored; the record's `event_hash` returned for the
  pending receipt, and on the `_recorded_already` path (`core/audit/_decisions.py`) read back,
  in the read that path already makes, as the committed `decision.created` event's `hash`, never
  the answering try's own (spec §9.2);
- `core/log/` (new): `integrator.py` (the try-lock on Postgres; the read; the link check; the
  checks before signing: the previous committed head, the one of greatest `(size, time)`,
  verifies, the stored tiles give its root, and it extends by a consistency proof from those
  tiles the newest head known outside the database, the last signed in memory and the
  export's `checkpoint`, read on start and at least once a minute; after a keyless period or a
  hold, the unsigned tiles recomputed from the leaves before the first head; assign leaves and
  key leaves; extend tiles by appending; the head's time; a heartbeat only with a time strictly
  later than the previous head's, else skipped; the hold while the head's time would be more
  than 300,000 ms ahead of the signer's clock; sign; one write with `COMMIT`; on SQLite the
  snapshot read and the short write guarded on the last leaf **and** the last head's `(size,
  time)`; at most 4,096 events a batch; heads released only as read back), `tiles.py`, `heads.py` (the
  key, the note, rotation), `walked.py` (the checkpoint of the walk, `log_walked`: under a MAC of a
  key derived from the log's key, taken where it holds, else a walk from leaf 0), `receipts.py` (build a receipt from tiles; the pending form); it
  builds with `log_format` and verifies with it;
- `core/audit/_verify.py`: each leaf against its event (`reason: "log"`), its `org` against the
  stream key of the event's payload and subject (spec §4);
- `server/log_routes.py` (new): `GET /api/log/head`, `/api/log/keys`,
  `/api/log/receipts/{decision_id}` (`?event=`), `/api/log/proof/consistency`,
  `/api/log/stream` (an organization's own leaves with their payloads, scoped as the audit
  routes are), `/api/log/tile/...` (hashes; entry bundles only of the caller's organization);
  `server/auth.py`'s table (receipts and streams under `read`); the `receipt` member,
  `Prefer: wait` and `Mendari-Answer-Salt` on the three plain-JSON decide routes,
  `POST /api/agents/{namespace}/{name}/decide`, `POST /api/agents/{namespace}/{name}/fhir/decide`
  (`server/decide_routes.py`) and `POST /api/smart/decide` (`server/smart_routes.py`); none on
  `POST /fhir/$decide` or CDS Hooks (spec §9.1);
- `server/app.py` (the integrator thread at start, stopped on drain), `server/scheduled_routes.py`
  (`/api/internal/log`: the hosted scheduled integration), root `vercel.json` (its schedule, at
  the interval the platform's plan allows), `server/health_routes.py` and `dashboard/system.js`
  (the lag), `alerts.py` (`log.lagging`, `log.order`, `log.untrusted`, `log.clock`);
- `cli.py`: `mendari log rotate-key` (an introduction at the next batch, signed by both keys; refused
  where the key document has no room for it: 256 introductions, 4 MiB, spec §7.4);
- `settings.py`, `install.py`, `deploy/site/mendari-site` and both settings tables:
  `MENDARI_LOG_KEY`, `MENDARI_LOG_NEXT_KEY` (for a rotation), `MENDARI_LOG_BATCH_MS`,
  `MENDARI_LOG_LAG_ALERT_S`, `MENDARI_LOG_ORIGIN`;
- `core/failpoints.py`: `log.integrate.read`, `log.integrate.write`, `log.sign`;
- `tests/pins/mendari-engine-5.json` (`MENDARI_WRITE_PIN=1`).

**Tests:**

- `tests/test_log_migration.py`: 4 to 5 on SQLite and Postgres with a chain in it; the bridge
  names the head; each older engine, 0.4.0 to 0.4.2, is fenced (`-m older`); every event before the bridge hashes
  as before; `audit verify` holds after.
- `tests/test_log_integrator.py`: batches of 1, 255, 256, 257, 4,096 and 10,000 events (the
  last in three batches); two integrators racing on Postgres (one gets the try-lock, the other
  does nothing) and on SQLite (the guard drops the loser's write), among them a heartbeat and
  a batch that read one head, the heartbeat's clock ahead of the batch's: the second to write
  starts again, and the committed heads' times never fall as `(size, time)` rises; a
  heartbeat whose time would equal the previous head's is skipped, never refused by the key;
  no uncommitted head is
  observable through any route, log line or export, in either race; a crash at each fail point
  (nothing half written, the next run integrates it); a planted event made visible late (the
  link check holds the batch, `log.order` fires after its retries, nothing is signed over the
  hole); a row of `log_tiles`, `log_leaves` or `log_heads` altered in the database (the
  integrator refuses to sign, `log.untrusted`); the database rolled back to before the
  exported `checkpoint` (refused, `log.untrusted`), and to before a head the running
  integrator signed and has not exported (refused, from memory); the same after a restart, past
  heads committed and not exported (not refused: the residual of ADR-0039 point 4, which
  `test_log_client.py` catches with a client holding one); a tile altered during a keyless
  period (found when the tiles are recomputed before the first head); the database's clock
  jumped an hour ahead and back (the leaves carry it, the integrator holds and `log.clock`
  fires, decisions go on, heads resume within 300,000 ms of real time and cover everything);
  the signer's clock 10 s behind the database's (the head's time is its newest leaf's); the signer down for 60 s while decisions go on (they
  all record; the log catches up in order); no key (tree built, heads unsigned, then a key set:
  one head covers all); a heartbeat head of the same size stored; a rotation (the key leaf at
  `from - 1`, heads before signed by the old key, after by the new); a slow log (one event a
  batch for 1,000 batches) keeps one row a partial tile.
- `tests/test_log_walked.py`: a process that starts walks from the checkpoint and ends with the
  memory a walk from leaf 0 ends with; one is written with a head once the walk is a turn past it;
  none without a key; one altered, swapped, gone, replayed (a longer walk, which meets what was
  altered after it), from another database, from before a rotation, past the log, or whose right
  edge the stored tiles do not hold costs at most a walk from leaf 0.
- `tests/test_log_lock.py`: the ratchet's sites unchanged; the integrator's sessions are never
  exclusive; a decision's statements under the lock: 1.
- `tests/test_log_receipts.py`: the receipt-carrying routes are exactly the three of spec
  §9.1 (a test lists every route that answers a decision); each one's `receipt`, pending then
  full; the full one names the pending one's event; `Prefer: wait=2` full within it at a batch of 200 ms, with no
  integration in the request at a site; `202` before; a receipt by `?event=` for an E4 effect
  receipt's event; `POST /fhir/$decide` and CDS Hooks carry none and their callers fetch one;
  who may fetch (a member with `read`; another organization's `404`).
- `tests/test_log_answer_commitment.py`: the **bytes served over HTTP**, less what spec §9.3
  leaves out, recompute `answer_sha256` for every route that carries a receipt or is listed in
  §9.3, under each PHI mode, with release tokens on and off, with and without `outputs`, with
  the notice, floats and non-ASCII included; a cut `COMMIT` (failpoint) answered by
  `_recorded_already` verifies with the salt served, and its pending receipt's `event_hash` is
  the committed `decision.created` event's `hash`, read back, and equals the leaf's once
  integrated (not the answering try's own); a decision rebuilt after `StopsMoved`
  verifies; a caller's own salt is used, and a malformed one is `400`; the salt is in no table,
  no log line (canary); a replay carries the receipt and no salt, and verifies with the
  caller's salt where `replay.complete`.
- `tests/test_receipt_under_hash_mode.py`: the program's trial: issued under `hash`, then
  verified with only what the caller holds, by both verifiers.
- `tests/test_log_erasure.py`: the five cases of ADR-0039 point 7, each claim checked after
  each: an input erased, a purge, a key made unreadable, a note erased, a hold's reason.
- `tests/test_log_tenancy.py`: an organization's routes serve only its own entries, payloads
  and stream; tiles carry hashes only.
- `tests/sim/`: the integrator as a client of the simulator, its fail points cut; the
  invariant "every committed event becomes exactly one leaf, in `seq` order" checked on every
  seed; seeds recorded again where the draw order moves (ADR-0031).

**What a caller gets, as built (2b-1).** Where the plan or the specification left a choice, the
narrowest reading, here so a review can overturn it:

- Every `decision.created` holds `answer_sha256`, not only the three routes' (one payload shape
  for the mark's pin and `_chainable`). A decision whose answer has no view (`POST /fhir/$decide`,
  CDS Hooks, the command line, an evaluation) commits to `{"decision": D, "outputs": {}}` under a
  salt drawn with it and served to nobody: no one can check it, and nothing is learned from it.
- The view is made by `log_format.answer_view` itself, from the JSON text the route writes
  (`json.dumps` as FastAPI's `JSONResponse` calls it), so the engine and a caller run one rule;
  the route draws the salt (or reads `Mendari-Answer-Salt`) before anything else runs, and
  `Decision.decide`'s `answering` carries it to every try and rebuild.
- `_recorded_already` answers the committed event's hash where the record's digest matches the
  try's, its one read joining the event; the commitment matches too, the salt being drawn once
  per decision before its first try (`Decision._record`), so no payload is compared. A caller of
  `AuditStore.record` itself that gives no `answer` gets a salt drawn per call, served to nobody.
- `Prefer: wait=<n>`: an integer 1 to 5 (one digit) in one preference of the header
  (comma-separated, its parameters after `;` ignored); any other value is no wait at all, not a
  clamp (RFC 7240 lets a server ignore a preference). The request waits on `app.state.log_signal`
  (`core/log/receipts.py` `Signal`), which the integrator's thread notifies after a turn that
  signed (**the seam phase 2b-2's thread calls**: `Signal.notify`), reads the receipt again each
  time, and once at the end; it integrates nothing. Until that thread exists a wait runs out and
  the receipt is pending. The request keeps its model slot while it waits (ADR-0029, point 6):
  the slots bound the threads that decide, and a wait is one of them; `decide.prefer_wait`'s round
  trips are recorded with that thread (2b-2), whose batches decide how many reads a wait makes.
- A full receipt is checked (its inclusion in the head it names) before it is served; a tile that
  does not hold is `503` on a log route and a pending receipt in an answer (an answer is never
  held back). `event` is left out of a receipt that would pass 32 KiB with it (in an answer, with
  its salt).
- An event chained before the log was opened (at or before the bridge's `seq`) is never a leaf
  and has no receipt: `GET` is `404`, and a replay of such a decision carries none. The bridge's
  own row, whose `seq` is that last event's, is never read as the event's leaf.
- The routes: `/api/log/head` is `{"origin", "note"}`; `/api/log/keys` the keys document as
  bytes; `/api/log/proof/consistency?from=&to=` `{"proof": [...]}`, `404` unless
  `0 < from <= to <=` the newest head's size; `/api/log/stream` `{"org", "head", "leaves":
  [{"index", "leaf", "payload", "proof"}]}`, `?from=` (an index) and `?limit=` (256, at most
  1,024), its proofs in the newest head, a caller bound to an organization always its own
  (`?org=` is open mode's, as every scoped route ignores another organization's name); the tiles
  under `/api/log/tile/` in section 8.1's names, cut to the newest head and only at the width it
  calls for. The whole tree's entry bundles (`tile/entries/...`) hold every organization's, so
  they are served only to a caller bound to none (open mode); a caller's own entries are
  `tile/org/<N>[.p/<W>]`, section 8.2's organization bundle without the opaque bundle id (which
  belongs to the hosted store, phase 6: the route already knows the caller's organization).
- A replay (`decision_replay`) carries the original decision's receipt without `answer`: pending,
  named from the replay's own read of the decision's events (each joined to its leaf, so the
  replay costs no round trip more), or, once the log holds the leaf, as `GET` gives it.
- `log.receipt` (a reader's full receipt) is recorded in the round trips' baseline: 6, one read
  session, nothing under the lock.

### As built (2b-2, 2026-12-10)

- What `tests/test_log_integrator.py` (2a) did not cover of this phase's list, now held: the
  alerts that reach a person (`log.order`, `log.untrusted`, `log.clock` once an episode, and
  `log.lagging`), a crash at each fail point through the runner, the thread itself (started by the
  lifespan, its turns on it alone, stopped by the drain and the lifespan, none on Vercel), the
  scheduled integration, a rotation and a new log (`tests/test_log_runner.py`,
  `test_log_scheduled.py`, `test_log_commands.py`). The simulator's log plan and its invariant on
  every seed were 2a's (`tests/sim/simulator.py`, `judge_log`); this phase moves no draw.
- **Where the plan proved wrong, the narrowest reading:**
  - the thread runs only where `MENDARI_LOG_KEY` is set: without one nothing is signed, and a
    thread turning every batch would race every turn a test or an operator drives (on Postgres a
    turn that finds the log's lock held does nothing). The first turns with a key make the leaves;
  - `mendari log reopen` runs eleven plain statements under the chain's lock, not three (ADR-0039,
    point 12, as built): a list of writes cannot delete a table's rows by a predicate and write it
    again;
  - it tries the log's lock on Postgres rather than waiting for it, and is refused while a turn
    holds it: waiting under the chain's lock for a lock an integrator holds outside it would break
    invariant W (`tests/test_lock_tables.py`, `log_*` and `log.root` both ways);
  - an integrator that held the old log refuses a log of another name (`LogRefused(origin)`),
    besides the size it walked: the restart the runbook asks for is then the only way on;
  - the hosted `Prefer: wait` integrates nothing itself yet (point 5's "on Vercel, the request
    integrates"): a receipt there is full once the daily job has run. Left for phase 3;
  - the install makes `MENDARI_LOG_KEY` for a site installed before it (`install.ADDED_LATER`): a
    lost line is made again too, and the key then signs nothing there (`log.untrusted`), since the
    first key is in the database.
- Health costs one round trip more (`health/open/off` 7 to 8, `health/signed-in/encrypt` 11 to
  12, `tests/baselines/round_trips.json`): the log's lag, one statement in health's snapshot, read
  where the deployment's figures are shown (a deployment without memberships, and an operator's
  System view), never on a
  decision's path. The decision round trips and the lock ratchet's other sites are unchanged.
- `log.reopened` is a new code of `CodeSystem/audit-administrative-event`, a fixed resource, so
  `tests/test_terminology.py` fails until the release's version bump records its new content
  (`02a534ca518b8741`) under 0.5.0 in `PINNED`: the version is the release's, not this phase's.
  The pin of `mendari-engine/5` gained `log.reopened`'s keys by hand, as a whole run writes them,
  since no whole run passes before that bump. Recorded at 0.5.0's bump: `02a534ca518b8741` is
  that content at 0.4.2's version; at 0.5.0's, `da40b1c3d657ea7f`.
- `decide.prefer_wait`'s round trips are not recorded: the tests that drive a wait run with a
  thread whose batches race the counter (every thread is counted).

**Acceptance:** the whole suite on SQLite and Postgres, the browser suite, `-m older`; the pin
written; the lock ratchet and the decision round trips unchanged; the round trips' new
scenarios recorded.

### After the two reviews (2b, 2026-12-10)

Fifteen findings, each fixed with a test that failed first (ADR-0039 points 4, 5 and 12, "As
built, after phase 2b's reviews", say each decision):

- the stream and the organization and entry bundles are `admin`'s (they hold the deployment's
  administrative events); a new permission `receipt` lets a `decide`-scoped key fetch the
  receipts of its own decisions (EHR launches and CDS clients cannot be given the route);
- `Prefer: wait` waits on the event loop with the model slot given back, and only where this
  process signs; a read that fails answers the pending receipt (also on a replay);
- an organization's bundles are read by `org_n`, its place in its stream, through an index;
- `MENDARI_LOG_ORIGIN` is required beside a key and held outside the database: a name changed
  in the database alone is never signed; the installer writes it, `mendari-site upgrade` adds it
  and the key to an older `.env`, and a restore records the new name;
- `log.alive`, written by the runner once a minute, refuses a reopening beside a running engine
  (`--engines-stopped` otherwise); `log.failed` alerts a hosted run that raised, whose job the
  System view now lists, and the hosted lag bound defaults to 25 hours;
- the runner survives a lag read and a batch that raise, pages `log.lagging` when every turn
  raises, and tells its waiters of a head another engine signed.

## Phase 3: the site's export and clients

**Files:**

- `deploy/site/jobs.sh` (`log` every minute in the jobs loop, and in `daily`: export to
  `/backups/log/`, appending a head when the size changed and once a day, check that the new
  head extends the last exported one, print the head line, alert on failure),
  `deploy/site/README.md` and `docs/operations/` (the export folder, its growth of about 2.56
  GB per ten million events, copying `backups/` off the machine; as an option, the compose
  logging driver to `journald` or `syslog`);
- `cli.py` and `core/log/export.py`: `mendari log export --dir`, `mendari log verify --dir`
  (spec §10.4, with `log_format` only), `mendari log head`;
- `mendari/client/` (`_client.py`, beside `_releases.py`): the state per origin
  (`~/.config/mendari/log-heads.json`): the last head, the accepted introductions, and the
  heads not yet covered by an export with their receipt times (spec §10.3); §10.3 with the
  export check (the export's URL from configuration; `checkpoint` and `log-keys.json` from one
  snapshot; introductions from the export, or the engine's checked against it), the pending
  receipt kept until its full one is checked, `SplitView` with both notes (or both lists)
  kept; the trust entry from configuration only;
- `core/log/export.py`: `log-keys.json` written from the same read as the head it exports
  (spec §8.2), pending introductions included;

**Tests:**

- `tests/test_log_export.py`: the folder after 10,000 decisions verifies with both verifiers
  on a copy in another directory with no database; a head appended per change, never
  rewritten; a rewritten database row after export is found (`fork` or `tiles`); an export
  made between a rotation's introduction and the head that covers its key leaf verifies, its
  introduction pending; `log-keys.json` and `checkpoint` from one snapshot under a racing
  integrator.
- `tests/test_deploy.py` (existing, extended: `jobs.sh log`) and `tests/test_site_e2e.py`
  (`MENDARI_SITE_E2E=1`): the jobs container writes `backups/log/`.
- `tests/test_log_client.py`: the client over `client.json`'s sequences against a live server
  and a forked one (two databases from one backup, both serving); the export check finds a
  fork served to one client and exported for another, and a head never exported
  (`stale_export`); a client kept on a fork past the exported size, receiving a head every 10
  minutes while the export never passes that size, reports `stale_export` within `T` of the
  fork's first head; an honest export a minute behind reports nothing and never
  `rolled_back`; a stolen retired key's introduction served by the engine to a client whose
  last head predates the rotation is `fork` against the export's list, and its heads
  `missing_signature`; a database rolled back past heads committed and not exported, after an
  integrator restart, is `fork` for a client holding one of them.

**Acceptance:** an export made on one machine verifies on another from the folder alone (the
site end-to-end run); the client catches the fork, from its own heads and from the export.

### As built (3), 2026-12-11

Where the plan or the spec left a choice, the narrowest reading:

- **The engine answers, the jobs write.** The engine runs as uid 10001 and cannot write
  `backups/`, and the jobs container (the database's image, busybox) has no Python: `jobs.sh log`
  posts the last line of `heads.jsonl` and `log-keys.json` to `POST /api/internal/log/export`
  (`daily=0|1`, the jobs' secret), and the engine answers `200` with a USTAR tar: what the folder
  lacks (each level's tiles from the one the last exported size ended in, the bundles from the
  last one), `log-keys.json`, `checkpoint`, `append` (the line, only when appended) and `result`
  (`none`, `appended <line>`, `same <line>`, `refused <code>[ <at>]`, `another-log`). The jobs
  refuse a tile or bundle file that is there with other bytes, then write tiles, keys, the line,
  `checkpoint`, and keep `.log-status`, which the container's health check reads beside
  `.jobs-status`. A `404` (an older engine under a rollback) is passed over quietly. The
  minute's export is recorded as no scheduled run (one a minute would crowd the System view):
  its failure is the jobs' output, the health check and the engine's alert.
- **What is checked, all before anything is written** (`core/log/export.py`, one snapshot,
  `Backend.snapshot(long=True)`): the posted line's log (else `another-log`, and the jobs keep the
  folder as `backups/log-before-<time>` and ask again with nothing); the posted keys a prefix of
  the database's; the posted head verifying by the database's keys; the newest head verifying and
  its tiles giving its root (`tiles`); not smaller than the posted (`rolled_back`), the posted
  root the tree's at its size (`fork`), not earlier (`time`), and a consistency proof from the
  tiles (`tiles` where it fails, since the roots already agreed); each entry sent hashing to its
  level-0 hash (`tiles`). The exporter compares with the last line of `heads.jsonl`, never
  `checkpoint` (spec 8.2, now said).
- **Appended:** when the size grew, or on the daily run when the newest note is another head of
  that size (a heartbeat); otherwise nothing is appended, and `checkpoint` stays the last line.
- **The outside head reaches the integrator through the route:** the posted line, once it
  verifies by the database's keys (whether the export is then refused or not), is what the
  server's integrator holds the log to (`LastExported`, `Integrator(exported=...)`, read every
  `EXPORT_READ_S`). So a restarted engine on a rolled-back database signs one head over it at
  most before the next minute's export; from then on `log.untrusted`. A line signed by a key
  the rolled-back database does not hold is not passed on (its introduction is past the
  rollback): that restart signs until a person acts on the refused export. A refusal is the
  critical alert `log.export`, once an episode.
- **The jobs loop** wakes every minute: the day's jobs run when a day has passed since the last
  run (no record, or a clock set back: at once), the log's export otherwise. Before, a run more
  than 20 hours after the last ran at once (`SETTLED`); now a restart waits the day out.
- **`mendari log verify --dir`** reads the folder through a mapping that reads each file when
  `log_format.verify_log` asks (regular files under the folder only), with nothing of Mendari but
  `log_format`; it prints the TypeScript verifier's line with thousands separators. `mendari log
  head` prints the newest note exactly; `--entry` prints the root trust entry instead, the JSON
  both verifiers take. `mendari log export` prints `log: appended <line>`, `log: unchanged
  <line>` or `log: no signed head yet, nothing exported`.
- **The client** (`mendari/client/_logs.py`): the state file is
  `{"format": "mendari.client-log-heads/1", "origins": {...}}`, per origin the entry it was kept
  under (another entry configured starts the origin anew), `K`'s note, `I`'s notes, `U`, the
  evidence, `rolled_back`, and the pending receipts by decision id with the answer's commitment
  under the pending receipt's salt (never the answer). Written whole (a temporary file renamed),
  `0600`, under an `fcntl` lock where there is one. The export is read `checkpoint` first, then
  `log-keys.json` (spec 8.2 now says why that is one snapshot's view); the consistency proofs come
  from the engine (`/api/log/proof/consistency`). `log_receipt(decision_id)` is the log's receipt
  (the client's `receipt` is the action's, ADR-0037), the pending one looked up by the decision
  asked, not by what the served receipt names. `check_export()` answers `verified` when no head
  kept waits for an export. The vectors run through `LogHeads` with the state read back from the
  file before every step.
- **An older engine under these jobs.** A rollback runs an engine before the export under the
  new `jobs.sh`, and 0.2.0 answers the route `401` (an unknown route asks to sign in), as a
  wrong secret would. So on a `401` the jobs ask `?daily=2` with no credential: an engine with
  the route answers `422` before it reads one (the export failed: the secret), and an older one
  `401` again (nothing to export). The route is public in the access table, its secret checked
  in the route, as every scheduled route's: the site's end-to-end run found it missing there
  (`tests/test_system_routes.py` now asks it with sign-in on).
- **Left as it is:** a line of `heads.jsonl` torn by a crash in the middle of its append (a
  machine that lost power) is never cut by the jobs: since the re-check below, the jobs say it
  as torn and send nothing until a person removes the torn tail (the runbook says how). One
  export at a time writes the folder (`backups/.log-lock`).
- **Hosted `Prefer: wait` stays pending** (ADR-0039 point 5's phase 3 note, spec 9.2): a cold
  instance's walk, the `unchained` connections ADR-0038 gives no request, and no hosted export to
  hold an instance's head to before phase 6. Defaults settled, 4, says so.
- **`decide.prefer_wait`'s baseline**: the test stops the app's runner, posts with `Prefer: wait=5`
  on a thread, waits until the request waits on the signal, turns the integrator and tells the
  signal itself: 26 round trips, 6 sessions, 1 exclusive, the same each time, direct and pooled.
- **Tests:** "10,000 decisions" is 10,000 chained events (two organizations' streams and the
  deployment's): what the export reads does not depend on the events' kinds. The growth figure
  is measured: 4.5 MB for 20,001 leaves, about 225 bytes a leaf, so 2.3 to 2.6 GB per ten million.

### As built (3): the re-check, 2026-12-11

Two reviews of phase 3 (the export, and the client); every finding fixed, each with a test that
failed on the build's head first. The choices:

- **The log's name is held to the configured one** (review 1, finding 1). `archived` and
  `export` take the deployment's name (`origin`: the route `log_settings.origin`, the command
  line `MENDARI_LOG_ORIGIN`): a database whose log has another is `refused origin` (alerted once
  an episode, the folder untouched, the first export too); `another-log` only where the
  database's name is the configured one and the folder's last line another's; with no name
  configured, a folder of another log's is `refused origin` (nothing outside the database tells
  a restore from a rename). The jobs say `another-log`'s setting apart on stderr, and the engine
  writes `log.export` (`reason: another_log`) to the security log. The database's root key is
  not held to the engine's own key: from the second export on, `_keys_extend` holds it to the
  folder's `log-keys.json`, and a rename now cannot reset that.
- **What a crash leaves** (finding 2). Option (b): `>>` kept (a copy of the whole file a minute
  would grow without end), the tail checked before anything is sent (`tail -c 1 | wc -l`), and a
  torn line said with the runbook's repair (copy aside, `sed -i '$ d'`); a file that holds the
  start of what would be written and less is said `cut short`, never `would change`. `sync`
  after the tiles and keys, after the line, after `checkpoint`, only when something was written
  (`put` now skips a file that holds the same bytes, so a minute with nothing new syncs nothing).
  `mendari log export` says the same (`os.sync`, `why` printed). A write that fails is now said
  (`unwritten`), not only counted.
- **The off-machine copy** (finding 3): the guide's script runs on the backup host, copies the
  files that never change with `--ignore-existing` (said to skip, silently), refuses a
  `heads.jsonl` the copy's bytes are not a prefix of (`head -c | cmp`, since macOS's `cmp -n`
  says EOF on a file of exactly `n` bytes), then runs `mendari log verify` on the copy.
  `tests/test_deploy.py` runs the guide's own text. (Staged beside the copy since the focused
  re-check below.)
- **Verifier memory** (finding 4), measured here (load about 2): 300,001 and 1,000,001 leaves,
  `mendari log verify` 0.20 and 0.57 GB, 2.3 and 7.7 s; the TypeScript verifier 0.48 and 1.07 GB,
  8 and 25 s. The guide states 0.6 and 1.1 GB per million. A streaming §10.4 (memory bounded by a
  tile's path, not the tree) is phase 5's, beside its numbers; the second verifier's memory is
  reported to its author, not changed here.
- **Nits:** `_ExportFolder` refuses a path any part of which is a link, and lists only what it
  would read; `export.files_of`, used nowhere, is gone; the lock is a directory with a `holder`
  line (the container's name, the shell's pid and its start from `/proc`): a holder gone (its pid
  absent, or another process's) is taken at once, which a restart of the container makes, and any
  lock once `2 * PATIENCE + 1` minutes old (31), never a live slow export's.
- **The client** (review 2). A state file keeps a log under one entry: another is refused
  (`another_entry`) in every step, `state` and `pending`, and nothing is written (the reviewer's
  second option, so the evidence of a fork cannot be split across entries either). A corrupt,
  unreadable or unwritable file, or a lock held past `LOCK_WAIT_S` (10 s), is `state` (not the
  specification's `malformed`, which names what a log served). `log_receipt` and `check_answer`
  refuse, before the step and so before its head is kept, a receipt whose leaf is not
  `decision.created` of the decision asked (`event_hash`); `decide` keeps a pending receipt only
  when it names the answer's id (`event_hash`) and the configured origin (`origin`). `keep` keeps
  a replay's first commitment and refuses another event hash or commitment for the same
  decision. `decide` never raises after the engine answered: `Answer.log_failure` holds why the
  receipt was not kept. At most `MAX_PENDING` (1,000) pending receipts per log, oldest dropped and
  counted (`dropped`), about 7 ms a `decide` at the cap (0.5 MB); with no export configured `U` is
  cut to its first and last entries (spec §10.3 now allows it, and says the cost: a report at the
  first export check more than `T` after the last). The export is read through each file's cap
  (`MAX_NOTE_BYTES`, `MAX_KEYS_BYTES`), streamed over HTTP and capped from a folder, and only
  from a folder or `https://` (`LogTrust` refuses another scheme).
- **The one focused re-check of these fixes** (2026-12-11), every finding fixed, each with a
  test that failed first:
  - *A refused pending receipt.* `decide` keeps, for a decision whose answer's receipt it
    refused for what the engine sent (`origin`, `event_hash`, `malformed`: none, not a receipt,
    a status other than `pending` without being a full receipt; or a full receipt's check), the
    code (`unchecked`, by decision, `MAX_PENDING` at most), unless a pending receipt of it is
    kept; `log_receipt` and `check_answer` refuse that decision with it (after a fork's evidence,
    before anything else). A refusal that may pass when asked again (`consistency`, `time`,
    `state`, `no_head`, `too_slow`, `another_entry`) is not kept. A full receipt in an answer (a
    replay, once a head covers the decision: spec 9.2 lets a replay carry it) is checked at once
    against the pending receipt kept. The guide says which `log_failure`s are the engine's.
  - *A wrong entry claims nothing.* A new origin is written only where the step kept something
    (its state is not the empty one): a step that failed under a wrong entry writes nothing.
    `keep` and `refuse` need the origin kept (`no_head` otherwise), and the first `decide` for a
    log the file holds nothing of runs `log_head` first, so a wrong entry's `decide` claims
    nothing either (its `log_failure` is the head's check). Narrowest reading of "never write
    for a failed step": a failed step on an origin already kept still writes what the
    specification keeps (introductions taken stay taken, section 10.3).
  - *Dropped receipts.* The `decide` whose keep drops one names it (`Answer.log_dropped`), the
    count is `LogHeads.dropped(entry)`, and the dropped decision is kept as unchecked
    (`dropped`): its later checks refuse, nothing being left to check them against.
  - *The engine's log routes* are streamed like the export, each no further than its cap (the
    head `MAX_HEAD_LINE_BYTES` and 1 KiB of JSON, the keys `MAX_KEYS_BYTES`, a receipt
    `MAX_RECEIPT_BYTES`, a proof 65 hashes' worth: past it no proof was read, `consistency`), and
    every such read, the export's too, within the client's `timeout_s` in all (`too_slow`;
    httpx's timeout bounds each read alone). The waits' walk (`tests/support/waits.py`) reads no
    stream's body as a wait, so this one is held by a test (a host that sends a byte a second),
    not by the list; the other streamed reads of the package (`hub/client.py`'s archive,
    `standards/fhir_client.py`'s `request` and `download`) have their caps and no total bound:
    the same family, outside the log, left for the waits' walk to take in.
  - *Two clients on one file.* Each step names the head kept when its proof was fetched
    (`against`); under the lock, another head kept by then is `Moved`, nothing written, and the
    step is asked again with a fresh proof (`STEP_TRIES`, 5; then `state`). `log_head` reads the
    newest head again at each try, so a head read before another client kept a newer one is
    never said `rolled_back`.
  - *A fork found by another process* is said on `decide`'s answers too (`log_failure` a
    `SplitView` with the evidence), and nothing more is kept for that log.
  - *The off-machine copy* stages the night's folder beside the copy (`rsync --link-dest` over
    the copy, then what the site adds), checks `heads.jsonl` and `log-keys.json` extend the
    copy's (the keys' introductions by a few lines of `python3`, which the host has with Mendari)
    and runs `mendari log verify` on the staged folder, and only then moves it into place: a torn
    line is never installed, a restore's new log mixes nothing in, a site with no export yet is
    passed over. After a restore the guide says to set the copy aside and verify the site's
    `log-before-<time>` once; the script does not copy it (one each, once, is a person's call).
  - *The jobs.* The loop (`daily`, the container's first process) takes a lock that names
    another container at once (a recreated container's is gone); a run by hand still waits. A
    sync comes before every appended line, whether this run wrote a tile or not, and each is the
    folder's filesystem's (`sync -f`, else `sync`).
  - *Words.* `mendari log reopen` sets the database only and prints the name to set: the
    runbook and the guide now say `origin` is either that name not yet set on every instance or
    the database changed alone, and how to tell.
- **Not a finding, seen while checking:** `tests/test_client_contract.py::
  test_a_keyed_write_cut_at_its_commit_is_done_once[...decide-db.commit.after]` takes about two
  minutes at times (a key's lease runs out while the client asks again with no pause), on the
  build's head and on 9ccb910c alike.

## Phase 4: the registry

**Files:** `hub/registry.py` (`REGISTRY_SCHEMA` 4, tables, migration, the registry's
integrator on the same `core/log/`), the registry's log routes (`/v1/log/head`, `/keys`,
`/root`, `/recalls`, `/receipts`, `/proof/consistency`, `/tile/...`, entry bundles and payloads
of public kinds, `agent.yanked` among them), `hub/registry_keys.json` and
`mendari.registry-keys/2`, `hub/client.py` (§10.6 in every pull, the archive's digest against
the published event; the last head; `MENDARI_REGISTRY_MAX_HEAD_AGE_S`, 6 hours by default),
root `vercel.json` (the registry's half-hourly job, where the registry runs under `app.py`),
`tests/pins/mendari-registry-4.json`.

**Versions in another form, before the log opens** (spec §10.6). Releases 0.1.0 to 0.4.2 took a
version whose digits are another script's (`\d`), up to 64 characters and so past 255 bytes of
subject, and `recall` does not check the form of what it recalls. Before the log that harms
nothing, and refusing the recall of such a version would leave it in use. In the log one such
recall would stop every pull for good. So the migration to `mendari-registry/4` names every
stored version in another form that is not deleted, and refuses while there is one: the
operator deletes it (`mendari registry delete`; a deletion is listed as a recall, `/v1/yanks`).
After it, `recall`, and every other write that chains an event about a version, refuses a
subject in another form.

**Settled after two independent design reviews, 2026-12-12.** Keep the actual old head as
the bridge. In the same migration transaction, re-attest listed versions and withdrawals
by the minimal, chained public statements of spec §10.6. Keep an actor, claim and private
row evidence in the private event. Only approval makes a pending namespace's statements
public. Test the old and new paths, the two orders of approval against withdrawal,
concurrent migrations, and a withdrawal past the first integration batch. No signed head
may omit a known withdrawal. See ADR-0039 point 10 for the alternatives and limits.

**Tests:**

- `tests/test_registry_log.py`: the migration refuses a stored version in another form, names it,
  and passes once it is deleted; a recall, and every event about a version, of a subject in another
  form is refused once the log is open, and chains nothing;
  every registry write becomes a leaf; the namespace stream,
  each leaf's `org` the stream key of spec §4 (the namespace) for an `agent.published` event
  whose payload `org` is `null` and for one whose namespace is claimed (payload `org` the
  claiming organization's id), and each receipt of them verifies;
  the recalled set's hash after each `agent.yanked`, recomputed from public entries and
  payloads; an hourly head with no write; the root introduction signed by the acceptance key.
- `tests/test_registry_pull_log.py`: the program's trial, a recorded registry served forked,
  rolled back, with a recall withheld by a stale head and by a fresh head whose `recalls` line
  leaves it out, and with another archive under a valid receipt: each refused with its code;
  an honest pull passes; a registry with no log pulls with a warning until the client has seen
  one of its heads, and is refused after; a registry pinned on first use is trusted through its
  root introduction.
- `tests/test_registry_acceptance.py` (existing, extended): `mendari.registry-keys/2` read
  beside the shipped list it replaces.

Review follow-up, 2026-12-12. The offline decision checks both a pin and its
digest in one statement with two indexed lookups. Each organization has a
separate setting per registry, keyed by hashes of the organization and the
normalized registry URL from the admitted build. The digest covers the whole
pin, including its root and signed list. A commit updating the log pin also
updates that setting on the unchained pool. Legacy versions start observing
the same binding when their registry first supplies a verified log. The
engine /5 origin document and chained payloads keep their released shapes.
This detects the loss or reversion of one side. Reverting both sides needs
independent evidence at recovery. See `tests/test_registry_cache_withdrawals.py`
for loss, early replacement, a second organization, restart, interrupted
directory moves and the approval view. The two signed time bounds and the
idle final turn after a key change are in `tests/test_registry_log.py`.

The next independent review covered legacy machine copies and restoration
of the machine pin file alone. Each normalized registry now has a separate
local checkpoint. Its steady state holds the address digest, public root
fingerprint and digest of the exact accepted pin. A log change under the
existing pin lock first saves the predecessor digest, successor state and
any consistency proof alongside the new binding. The client replaces the
pin file, then finalizes the small checkpoint. Each replacement syncs the
file and, on systems that support it, its directory. No HTTP is performed
while this lock is held. Ordinary publisher updates keep their single write.

Only the exact predecessor can be advanced, after checking key history,
signed heads, the consistency proof and the old withdrawal set. A pin
already equal to the successor needs only finalization. Recovery preserves
other registry and publisher entries. An interrupted write, missing companion
or stale pin holds decisions. The offline verdict is cached by both files'
identities and the loaded build's registry and subject. A reader rechecks
both file identities after a cache miss. Losing or restoring both files
together remains outside this local check.

The tests cut each file replacement and directory sync while advancing
the head and withdrawal list, restart in a separate process, and restore an
old pin beside a current checkpoint. They cover a retained fork, rollback,
key introduction, a changed consistency proof and a version with different
capitalization on a case-insensitive volume. The migration command checks
the configured signing identities before either store changes. A lost
signing turn reports more work until another turn confirms progress.

**Acceptance:** `mendari pull` refuses each tampered registry; the registry migrates on
Postgres with the hosted data's shape (`tests/test_hosted_data.py`).

### Registry identity and costs measured on 2026-12-12

The first signer and a later rotation enforce the two public commitments.
The same check covers an already completed rotation even when the retry
signs no new head. The registry keeps the acceptance key distinct from the
engine's current and next keys while log signing is disabled. An older
unsigned publication may still be counter-signed by the original key.

For publication, approval, counter-signing and a recall signed by the
registry, the existing opening reads one additional row. It has five
bounded public fields fetched by primary key, with no case data, private
key or archive. This closes the interval between an earlier check and
the signature's commit. The initial implementation returned up to five
rows. The single-row projection passed 243 focused tests. The measured
Postgres maxima for counter-signing, claim decisions and publishing rose
from 10, 22 and 11 rows to 11, 23 and 12. Recall stayed at nine. None of
the statement, parameter or byte ceilings changed. The two row fixtures
add only the public `log.acceptance` metadata entry.

## Phase 5: the numbers and the standard

- `docs/engineering-standard.md` row 6: its checks named (`test_log_vectors.py`, the
  verifiers' run, `test_log_tamper.py`, `test_log_export.py`, `test_log_client.py`,
  `test_registry_pull_log.py`), held by `tests/test_engineering_standard.py`.
- `docs/security/` threat model entries for a rewrite, a fork, a hidden recall, a swapped
  archive, the integration window, the volume leak at each of an organization's own events,
  a mislabelled `org`, heads committed and not exported rolled back by a database writer (and,
  before phase 6, every hosted head), a clock that jumped, each with its check or its stated
  limit (`tests/test_threat_model.py`).
- `scripts/bench_log.py` (new): the measurements below, with the machine's load beside each.
  Built and run for phases 2 and 3 on 2026-12-11 ("As measured", at the end).
- **Streaming §10.4** in `log_format.verify_log`, measured 2026-12-12. Three alternating
  pairs of runs over a million synthetic events in one stream reduced median peak RSS from
  532 to 59 MB. Median elapsed time went from 7.52 to 8.30 seconds. Space also depends
  on distinct streams and withdrawals. Both verifiers accepted the 245-head export.
  ADR-0039 records the conditions, sizes and separate stream-count trial.

The 10,000-event synthetic trials found a checkpoint walk that seeded only
the first page's organizations. A stream last seen at leaf 63 next appeared
at leaf 8,647, beyond the first 4,096 entries of the suffix. The full walk
passed but the suffix failed. The reader now looks up each new page's
unseen streams together at the fixed checkpoint boundary. It checks the
stored stream and predecessor against the event as before. On both SQLite
and direct Postgres, seeds 41 and 4101 verified all 5,629 events after
the 4,371-event checkpoint. Both export verifiers accepted all 10,002 leaves.
The three small-page regressions in `tests/test_log_verify.py` also check
that changing a returning stream's predecessor is still refused.

## Phase 6: the hosted store

The owner selected AWS S3 Object Lock with Neon for the app. See the
[hosted archive design](e5-hosted-archive.md), and there, for the work of one run as the
history grows, [runs that read what is new](e5-hosted-archive.md#runs-that-read-what-is-new-2026-12-19).
The object-store writer behind
`MENDARI_LOG_EXPORT_URL` (spec §8.2: tiles, `heads/` objects, a versioned `checkpoint`,
organization bundles under opaque bundle ids; retention locked in compliance mode for 6
years, versioning on, in an account apart); its read policy (spec §8.2: `tile/`, `heads/`,
`checkpoint`, `log-keys.json` and the root entry public; organization bundles readable by
their organization only, by scoped credentials or sealed, chosen with the provider; `org/`
listed to no reader); the scheduled export of every committed head; the hosted root entry
published there; the clients' export check pointed at it; the integrator's outside head read
from it. Tests: the layout verifies with both verifiers; a head served is exported within the
scheduled interval; an object cannot be overwritten or deleted under the lock (against the
provider's own test endpoint, or recorded as a manual check where it has none); an
organization bundle cannot be read with another organization's credentials or anonymously (or
opens only under its organization's key); `org/` cannot be listed; no path holds an
organization's id.

## What is measured and reported

Each figure the record gives is labelled measured or estimated; the build measures the
estimates.

| Number | How | Where reported |
|---|---|---|
| Tamper cases the second verifier catches | the corpus of `e5-log-vectors.md`, both verifiers | all, by name (statement 6) |
| Commit to signed head, p50 and p99 | `bench_log.py`: 8 writers for 60 s on Postgres at 0, 1 and 5 ms, batches of 50, 200 and 1,000 ms | the record and the program's numbers table; it settles `MENDARI_LOG_BATCH_MS` |
| Decisions a second and p50 with the log on and off | `bench_chain.py` with the integrator running, the same matrix | must not fall below the baseline's tolerance (`tests/baselines/bench_chain.json`) |
| A decision's round trips under the lock and in all | `test_round_trips.py` | unchanged: 15 (`decide/open/off/AUTO`) and 19 (`decide/signed-in/encrypt/AUTO`) in all, 1 under the lock |
| The log's own round trips | `test_round_trips.py`: `log.integrate`, `log.receipt`, `decide.prefer_wait`, `health/*` | the baseline (`log.integrate` estimated 3) |
| Integrator per batch | time to read, build, sign and write at 1, 100 and 4,096 events, on Postgres and SQLite; on SQLite, how long its write holds the database's write lock | the record |
| Lag with the signer down 60 s, and catch-up time | `test_log_integrator.py`'s scenario, timed | the record |
| Bytes | a decision's rows (`log_leaves`, tiles) on SQLite and Postgres at 10^6 and 10^7 leaves; `log_tiles` with its dead rows at one event a batch and at full load; answer (pending, full); export growth per million events | the record (measured now: 77 B and 161 B a leaf, 32.1 B and 34.0 B of tiles a leaf, 352 B and 2,073 B an answer, 256 MB of export a million events) |
| Verification | `mendari log verify --dir` and `verify-dir` at 10^6 events: time and peak memory | the record; E7's 10^7 run takes it on |
| Receipt check | one receipt, both verifiers, in Node and Chromium | the record |
| Signing | Ed25519 now; ML-DSA-65 (Mendari-named) | the record (34 µs and 411 µs at load 30 on 2026-12-08; Ed25519 27 µs at load 10) |

### As measured (phases 2 and 3, 0.5.0), 2026-12-11

`scripts/bench_log.py` (`head`, `store`, `lag`, `receipt`) and `scripts/bench_chain.py
--log-batch-ms`, on the shared development machine, each run begun at a one-minute load under 3
(the load as each began and ended beside each figure in the record: ADR-0039, "What it costs",
"As built, measured"). The engine's code measured is this branch's after the re-check
(`src/mendari/core` unchanged since `ee6c59f7`, the benchmarks' first commit); an earlier run of
the same script there, at 07:00 to 07:50 the same day, gave the same figures within a few
percent. All measured; what is computed or scaled says so.

- **Commit to signed head** (8 callers, 60 s, one server, Postgres): p99 79, 232 and 1,043 ms at
  batches of 50, 200 and 1,000 ms with the database 0 ms away; 71, 222, 1,035 at 1 ms; 82, 230,
  1,035 at 5 ms (p50 about 40, 120 and 535 ms). None was left under no head (the longest,
  1,127 ms at a batch of 1,000 ms). **`MENDARI_LOG_BATCH_MS` stays 200**: p99 under a quarter
  second at no cost in decisions a second against 1,000 ms (192 against 194 a second at 0 ms,
  172 against 173 at 1 ms, 58 at 5 ms); 50 ms takes 3 to 4% of them where the database is near
  (184 and 166), in both runs, for 150 ms off p99. Load 1.6 rising to 7.2 (the run's own
  servers and callers).
- **Decisions a second and p50 with the integrator running**: `bench_chain.py --log-batch-ms 200
  --check tests/baselines/bench_chain.json` holds (three runs, load 2.7 to 5.8), as does the
  same without it (load 2.7 to 6.0); round trips 19 a decision, 1 under the lock, in both.
  With and without, one process, 8 callers, direct: 190 and 194 a second at 0 ms, 174 and 178
  at 1 ms, 57.5 and 57.0 at 5 ms: within the runs' spread (up to 4%).
- **Integrator per batch** at a million leaves (load 2.1 to 2.2), p50: Postgres 3.4, 7.0 and
  159 ms at 1, 100 and 4,096 events; SQLite 64.7, 70.3 and 135 ms, its write holding the write
  lock 0.49, 2.1 and 12.8 ms. **A finding, fixed after the measuring step:** about 62 ms of each SQLite turn is
  the tiles' read (`_reads` in `core/log/integrator.py`): `sizes(size) AS (SELECT MAX(leaf) + 1
  FROM log_leaves UNION SELECT MAX(size) FROM log_heads)` scans both tables' indexes in full on
  SQLite (a compound subquery gets no indexed `MAX`), so a turn grows with the log: 2.1 ms at
  20,000 leaves, 14 at 200,000, 65 at a million, about 0.6 s at ten million (estimated), and
  `log_heads` grows by a row a batch. Written as `SELECT (SELECT MAX(leaf) FROM log_leaves) + 1
  UNION SELECT (SELECT MAX(size) FROM log_heads)` it is two index probes (12.6 ms to 0.014 ms
  at 200,000 leaves, the same rows). It is outside the lock on both backends and Postgres's
  planner already probes (3.4 ms a turn), so no decision waits for it; it did delay every
  SQLite head by it. Fixed in that form: at a million leaves SQLite's turn is now 0.93, 3.3 and
  70 ms p50 at 1, 100 and 4,096 events (load 4 to 5), and
  `test_a_turn_reads_as_much_of_a_large_log_as_of_a_small_one` counts SQLite's steps for each
  of a turn's reads at two sizes of the log a tenfold apart.
- **The signer down 60 s** (load 2.4 to 5.7): 23,814 events on Postgres and 48,214 on SQLite
  under no head, the oldest 60.2 and 60.3 s old; caught up in 1.03 s (6 turns) and 0.88 s (12).
- **Bytes**, a million leaves (load 2.0 to 2.9): `log_leaves` 122.4 B a leaf on SQLite and
  201.3 B on Postgres with their indexes; tiles 34.3 B and 35.0 B (41.1 after `VACUUM FULL`); so
  675 B and 1,018 B a decision at 4.31 events, against the 470 B and 841 B the design's tables
  gave (the table as built has four indexes on SQLite: `leaf BIGINT PRIMARY KEY` is not the
  rowid, and `(org, org_n)` has one too). At one event a batch, `log_tiles` 50.0 B a leaf on
  SQLite and, on Postgres, 3,886 B a leaf as left (the replaced partial tiles, out of line, not
  yet vacuumed) and 49.1 B after `VACUUM FULL`. Ten million leaves on Postgres (`store
  --bytes-only`, 17.5 minutes, load 2.3 to 3.3): `log_leaves` 2.01 GB (201.1 B a leaf), tiles
  344 MB (410 MB after `VACUUM FULL`), the same a leaf as at a million. SQLite at ten million
  was not run (with the scan above, its fill and integration would take over 20 minutes more);
  1.22 GB of `log_leaves` is scaled from a million (estimated). Answer: a pending receipt 350 B,
  a full one 1,422 B at 22,116 leaves.
- **Export**: 229.1 MB a million events (the organization `default`), 10.6 s from SQLite and
  15.4 s from Postgres.
- **Verification** of that export: `mendari log verify --dir` 7.6 to 7.8 s and 540 to 564 MB at
  peak; the TypeScript `verify-dir` 22.9 to 23.2 s and 1,049 to 1,069 MB (load 2.2 to 2.3): the
  re-check's 7.7 s, 0.57 GB, 25 s and 1.07 GB again.
- **One receipt checked** (pending receipt and answer with it, load 2.8): 0.198 ms in Python,
  0.408 ms in Node, 0.2 ms in Chromium 153 (its clock in steps of 0.1 ms), p50 of 200.

### The engine's log checked from outside, locally, 2026-12-16

Development observations, on a shared machine under load, with synthetic data. No hosted engine or
archive was asked anything.

**What was run.** `scripts/check_engine_log.py` against a real `mendari serve` process on SQLite and on
Postgres 16, sign-in on, organizations `north` and `south` both deciding
(`tests/support/served_engine.py`, `tests/test_engine_log_check.py`). The follower holds north's viewer
key and the trust entry, and never reads the database. `mendari.log_format` and `verifiers/log` get the
same bytes and keep a state each. What both said:

| The operator's act | Both verifiers |
|---|---|
| Two heads, a rotation, a third head, an export after each | valid, with the receipts of a decision before and after it |
| Every event after a head deleted, the log's tables put back | `consistency`; the script adds that the head is smaller than before |
| The same, then other decisions past the old size | `fork`, and `fork` from then on |
| The first decision's event changed, the chain and the log made again | `fork` |
| An export an hour and a minute behind a newer head | `stale_export` (valid within the hour) |
| No head signed for over two hours | valid, and late (exit 22) |
| Another decision's valid receipt served for the one asked | `event_hash` |

The engine itself refuses to sign over a rewrite that leaves the first key written down
(`log.untrusted`), so the rewriting operator in the test deletes that too. From a kept size that is a
power of two no proof shows a fork (section 6.4), and the head is refused as `consistency`: the test goes
past such sizes.

**After an independent review, the same day.** Nine findings, all real, all fixed in the script, with tests in
`tests/test_log_coverage.py` on a simulated operator (no engine process) and on the served engine for the
log cut short:

- The evidence has two kinds of line: the head as it arrived, saved first, then what came with it (the
  size its proof is from, the proof, the keys). An engine that drops the keys or proof request leaves the
  first alone. The next runs ask again. Before, the head was lost, and so was the export's check.
- With no answer to a proof request, both verifiers still get the head with an empty proof: a late export, a
  bad signature or a fork at one size is refused, and `consistency` alone is no verdict.
- `coverage` exits 20 on a saved head whose proof does not hold and 2 on one never shown to extend the
  others. Both were 0. Empty evidence, and a store with none of the heads, exit 2.
- A folder with evidence and neither verifier's state is not followed again.
- A failure of this machine (disk, permission, address, key, state file) is exit 2, never a traceback, and a
  line that could not be saved whole is taken back.
- A head counts as stored under the `Size` and `ETag` of its bytes alone (MD5, so S3's own encryption: the
  archive's bucket policy requires it).
- The export's host is compared by name, whatever its case, last dot or port. An alias is not seen.
- Each of 33 protections was removed from the script one at a time, and a test failed each time.

Known limits: a follower restored from an older copy of its state leaves heads that `coverage` can never
place, and it says so with exit 2 from then on. An engine that always drops the proof of one head it
served keeps the follower at exit 2, not 20: that is not evidence of a fork, only of a head it would not
prove.

**What a caller learns** (`tests/test_log_isolation.py`, every route of the log by every caller):

- Nobody signed in, or a wrong key: `401`, the same for every address, existing or not.
- A viewer, a service key, a reviewer: the heads, keys, proofs, hash tiles and receipts of their own
  organization's decisions. Not the stream, the bundles or the archive (`403`).
- An administrator: those too, its own organization's alone, whatever `?org=` says.
- A decide-scoped key: the receipts of the decisions it asked for (each carries the head it is proved
  in). A FHIR-scoped key: nothing.
- Another organization's decision or event is answered exactly as one that does not exist: status, body
  and headers. Time to answer was not measured.

No leak was found that a small change closes. Recorded, and open:

1. **The others' count, together.** Sizes and indexes count every organization's events (section 12).
   A tree for each organization would hide it and is another format.
2. **`prev_hash`.** An entry carries the hash of the event before it, whoever's. No route answers for
   another organization's hash. Whether some kind of event has fields guessable enough to confirm a guess
   by its hash was not examined.
3. **The health page's lag.** In `claims` mode `GET /api/health` shows any reader how many of the
   deployment's events no head covers yet. The heads say as much a moment later.
4. **No credential for the log alone.** A follower's key is a viewer's, and reads its organization's
   whole audit trail. Proposed, not built: a permission `log`, held by each role that has `read`, that the
   routes `head`, `keys`, `proof/consistency` and `tile/<L>/...` ask for, and a scope that grants it
   and nothing else (no receipt, no health details). It needs no table, event kind or payload key. Before
   building it: what a running 0.5.2 does with a key that holds a scope it does not know, and the owner's
   yes to a new kind of credential.

**Still open for requirement 6:** the same follower on the hosted engine, with a key the owner makes; a
whole live export with the bucket's own listing, for the longest gap; retention and access tried on the
live bucket (`e5-hosted-archive.md`). None of it is claimed here.
