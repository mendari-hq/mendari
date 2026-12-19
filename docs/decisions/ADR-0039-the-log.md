# ADR-0039: The log

## Status
Accepted, 2026-12-09, by the owner. Proposed on 2026-12-08, revised the same day after two
independent design reviews (one of cryptographic and protocol soundness, one of cost, yield and
fit), and again after a focused re-check of those fixes. The format, its two verifiers and its
vectors are built (point 9; spec §13), and the engine's log (`mendari-engine/5`: its tables, tiles,
heads and integrator, and `audit verify`'s checks) is built in wave E5's phase 2a and released in
0.5.0; what building them settled is written into the points it changes (introductions, on 2026-12-10:
point 4; the organization's size, point 1; the integrator's memory, its fence and its losers'
reads, point 4, after phase 2a's two reviews; on 2026-12-10, in phase 2b, how the integrator runs,
alerts and is rotated, point 4, and a new log on a restored database, point 12). Drafted for wave E5 of
the engineering program (`notes/engineering.md`, "E5. The log"; statement 6 of
`docs/engineering-standard.md`) from `main` at release 0.4.0 (`1edf103e`), and its round trips,
marks and pools checked again at 0.4.2 (`9c3d441a`): unchanged. Its specification is
`docs/spec/log.md`, its test vectors are planned in `notes/plans/e5-log-vectors.md`, and its build
plan is `notes/plans/e5-log.md`. The defaults the revision settled are listed under "Defaults
settled", each with the alternative it was chosen over.

Every figure below says whether it was **measured** or **estimated**, and how. Times were
measured on 2026-12-08 on the shared development machine, first at a load average of about 30
(1 minute), again at 6 to 15; they are upper bounds for that reason. Sizes were computed
exactly from the events of `mendari demo`'s run, written to a SQLite file instead of memory
(206 decisions, 888 events), and table sizes were measured by filling the proposed tables in
SQLite and in the suite's own Postgres container (`mendari-pg-test`, Postgres 16), with
throwaway scripts kept outside the repository.

## Context

What exists (read from the code at `1edf103e`):

- **The chain.** Every chained write appends to `audit_events` (and the registry's to
  `hub_events`) under the chain's lock: `hash = SHA-256(prev ␟ subject ␟ kind ␟ payload ␟
  time)`, with `␟` U+001F (`core/audit/_chain.py`, `_chain_hash`). Since ADR-0038 a decision's
  record is one statement under the lock, and every exclusive session is one statement but the
  named exemptions. A chained event's `time` is the database's clock (`clock_timestamp()` on
  Postgres, `strftime('%f')` on SQLite), never earlier than the event before it
  (`clock.chain_timestamp`), written `YYYY-MM-DDTHH:mm:SS.fff+00:00`, the form every release
  since 0.1.0 has written.
- **Checkpoints.** The chain's head is recorded in the database (`audit_checkpoints`) and
  signed once a day as `mendari.checkpoint/1`, Ed25519 over canonical JSON, by
  `MENDARI_CHECKPOINT_KEY` (`core/checkpoint.py`). The registry signs
  `mendari.registry-checkpoint/1` when its operator asks (`hub/checkpoint.py`).
- **What that cannot show.** The chain is unkeyed: whoever can write the database can rewrite
  it and it verifies again. A daily statement kept elsewhere shows a rewrite from before it,
  and nothing after. There is no proof that one decision is in the chain short of the whole
  chain; nothing a caller can check offline; no page that specifies any of it; and the
  registry's client never reads the registry's head (`notes/engineering.md`, "Where it
  stands").
- **What a decision chains** (measured, `mendari demo`): 888 events for 206 decisions, 4.31 a
  decision on average (median 2, at most 8): `action.proposed` 268, `decision.created` 206,
  `action.resolved` 147, `output.held` 91, `review.resolved` 88, `output.resolved` 88. A
  payload is 222 bytes on average, 441 at most. `audit_events` holds 1,921 bytes of values a
  decision, and 2,843 bytes of SQLite pages with its indexes.
- **`decision.created`'s payload** is `org` and `record_sha256` (100 bytes in the demo), and
  `requested_by` only where sign-in is on or a CDS client's token was verified
  (`core/audit/_decisions.py`).
- **A decision's answer is finished after its record.** `/decide` builds its body in the route
  once the record committed: `decided.to_dict()`, then, where release tokens are on, a signed
  `release` token on each released action, made from that action's place on the chain, read
  after the commit (`server/action_routes.py`, `decided_with_tokens`), then `outputs` and
  `notice` (`server/decide_routes.py`). `POST /api/agents/{namespace}/{name}/fhir/decide`
  (`server/decide_routes.py`) and `POST /api/smart/decide` answer plain JSON,
  `{"decision": …, "task": …, "notice": …}`; `POST /fhir/$decide` (`server/fhir_routes.py`)
  answers FHIR resources, and CDS Hooks cards. A replay (ADR-0037) rebuilds the answer from the
  record and adds a `replay` member.
- **A decision's record is retried.** `core/decision.py` records through `retried(...)`, and
  each try prepares its write again (`_prepared`); a try that meets its own earlier commit is
  answered through `_recorded_already`, which compares `record_sha256` only
  (`core/audit/_decisions.py`). The events that committed are the earlier try's, with that
  try's `prev_hash`, time and hashes, not the answering try's.
- **PHI modes.** Under `hash` no input is kept and the input's hash is keyed; under `encrypt`
  the input is sealed apart from the chain and may be purged; notes are salted commitments
  whose salt is kept only with the note (`core/phi.py`, `core/audit/_notes.py`). A caller's
  answer is not the record whose digest is chained (`to_record` relabels input issues and
  drops actions), so a caller cannot today check anything against the chain.
- **Signed formats since ADR-0035.** `mendari.release/1` (ADR-0037) is a JWS in the general
  serialization, born ready for ML-DSA-65, with its keys introduced by the key before
  (`release_format.py`).
- **The `unchained` pool** (ADR-0038, point 5): on Postgres, READ COMMITTED transactions on a
  pool of at most 2 connections, no advisory lock, shared by upload parts and job slices; on
  SQLite, a `BEGIN IMMEDIATE` transaction, which is the database's one write lock, the same
  one every chained write takes (`core/db.py`, `unchained`).
- **A site's backups** are `pg_dump` files in `deploy/site/backups/`, a folder on the host
  bound into the jobs container, which runs the daily checkpoint, the backup and the checks
  (`deploy/site/jobs.sh`); its output goes to the compose logging driver (`json-file`).
- **The hosted service** has daily crons only (root `vercel.json`); the registry, when on, runs
  in the same app (`MENDARI_REGISTRY=on`, `/registry/v1/...`).
- **A newer mark is refused.** A release refuses to open a database whose mark names a newer
  schema than its own (`core/db.py`, "made by a newer Mendari").

The program asked that before any code the specification settle what an outsider can check:
whether "these are all the events of this decision, up to this head" is provable; that a leaf
holds no free text and a nonce; what a head reveals of volume; what stays provable after an
erasure, a purge or a key destroyed; and who distrusts whom in each form.

## Decision

### 1. The leaf

Every chained event becomes one leaf, in the order of its `seq`. A leaf's entry is
(`docs/spec/log.md` §5.1):

    framed("mendari.log-leaf/1") || u64(seq) || framed(time) || framed(org)
    || framed(subject) || framed(kind) || u64(org_prev)
    || prev_hash (32) || event_hash (32) || nonce (16)

- **No free text.** `time`, `org`, `subject` and `kind` are a timestamp, an organization's id,
  a chain id and an event kind, all made by the store. The payload is not in the leaf; it is
  bound by `event_hash`, the chain's own hash, so the tree and the chain prove the same events.
  A `decision.created` leaf is 222 bytes with the organization `default` (measured; 220.8 on
  average over the demo's 888 events), 251 with a 36-character organization id, and about 470
  at most: an organization's id is at most 255 bytes of UTF-8 (`core/tenancy.py`,
  `MAX_ORG_BYTES`), refused where it comes in (an account, a sign-in's claim, a SMART
  registration) and again by the chain (`_chainable`), so no event a leaf cannot hold is ever
  chained.
- **A nonce.** 16 random bytes per leaf, drawn when the leaf is made and kept with it
  (`log_leaves`). Siblings in someone else's proof are leaf hashes; without the nonce a leaf
  hash of a guessable event (an outcome at a known minute) could be confirmed by guessing.
- **The organization's previous leaf.** `org_prev` is the index of the previous leaf with the
  same `org` (0: none; index 0 is the bridge, which has no organization). With it, anyone
  holding an organization's leaves proves that none of its events between two of them is
  missing (spec §10.5), and anyone holding all leaves proves it for every organization (spec
  §10.4). "All of this decision's events up to this head" is then the organization's leaves
  for that decision, up to its last leaf at that head. That the last leaf served *is* the last
  is shown once the organization has a later leaf, whose `org_prev` must name it, or by anyone
  holding all the leaves; a head alone does not show it (point 13, the map not taken).
- **What "complete" covers.** `org`, `subject`, `kind` and `org_prev` are labels the
  integrator gives. They are bound to the payload only where a verifier recomputes
  `event_hash` from it, so the stream route serves each leaf's payload (its own
  organization's) and spec §10.5 recomputes `event_hash` and checks `org` against the
  payload's **stream key** (spec §4): on the engine's log the payload's `org`; on the
  registry's the namespace, never the payload's `org`, which there names the organization
  that claims the namespace, or `null` (`hub/registry.py`, `agent.published`). A stream
  is therefore complete against any change after its head; against the integrator's labels
  only for whoever checks payloads, which the client does. Events on the deployment's own
  stream (a hold over every organization, `input_hash.epoch`, a user's record) are not in any
  organization's stream and not in its proof (spec §12).
- **The previous event's hash.** `prev_hash` puts the chain into the leaves, so an export of
  the leaves alone shows that no event was dropped, added or moved (spec §10.4, `chain`),
  where a gap in `seq` could otherwise be a rollback or a removal.
- **The encoding** follows ADR-0034's lesson: a label first, every variable field
  length-prefixed (u32, big-endian), integers fixed-width, no separator to escape, and no
  trailing bytes. Labels separate the kinds of entry (`mendari.log-leaf/1`,
  `mendari.log-bridge/1`, `mendari.log-key-leaf/1`, `mendari.registry-log-leaf/1`); RFC
  9162's `0x00` and `0x01` separate a leaf from a node.
- **Who makes it.** Not the decision. The leaf's index, `org_prev` and nonce are assigned by
  the integrator (point 4) outside the chain's lock, from committed events in `seq` order.
  Before it assigns a leaf it checks that the event's `prev_hash` is the previous event
  leaf's `event_hash` (a key leaf has none; the bridge's `head_hash` for the first event
  leaf). The chain already links each event to
  the one committed before it, so an event that became visible late cannot be skipped: the
  next event does not link, the integrator writes nothing, tries again briefly, and then
  alerts (`log.order`). The order of visibility (each `seq` is drawn under the chain's lock)
  is still tested (the plan's `test_log_order.py`), but the log's safety no longer rests on
  it, only its progress; it holds as well if ADR-0033's group commit lands.

### 2. One tree for the deployment

All organizations of a deployment share one tree, as they share one chain.

- **Why: one order across organizations.** The order of events across organizations is part
  of what the log proves. A hold over every organization (`org` NULL), a registry approval's
  revocation and a key's retirement are ordered against every organization's decisions
  (ADR-0037's stop order): "this decision was made after that hold was lifted" is a comparison
  of two leaf indices in one tree. Trees for each organization cannot prove it without
  anchoring each tree in the others. Cost is not the reason: a tree each would sign one head
  for each organization active in a batch, about 17 ms of CPU a second at 100 organizations
  and 5 batches a second with Ed25519 (34 µs a signature, measured at load 30), which is small.
- **What it reveals, at its true resolution.** A head's size is the number of events the whole
  deployment has chained, and an organization sees that count at **each of its own events**:
  every receipt names its leaf's index, every pending receipt is followed by one, every leaf of
  its stream carries its index and `org_prev`, and `GET /api/log/head` serves the newest head
  to every organization. Between two of its own consecutive events an organization therefore
  learns exactly how many events every other organization chained, together. With two
  organizations that is the other's count, event by event; with ten, the other nine's sum. At
  4.31 events a decision, a difference of 4,310 is about 1,000 decisions.
  - At a site with one organization it reveals that organization's own volume, which it
    already knows.
  - Nothing reveals any organization's content: siblings are hashes over nonces, and entries
    (leaf preimages) are served only to the organization they belong to (point 6).
- **What is done about it: nothing in E5, said plainly.** No rate limit on exported heads
  bounds this leak, since every receipt carries the count; none is claimed. Padding the tree
  and a tree for each organization are not taken (Alternatives); the leak is stated in spec
  §12 and in the threat model, beside the open question of padding.

### 3. The hash, the tree, the bridge

- **SHA-256, RFC 9162's Merkle tree** (§2.1): `H(0x00 || entry)` for a leaf, `H(0x01 || left ||
  right)` for a node, the largest power of two for the split. Inclusion and consistency
  proofs as RFC 9162 §2.1.3 and §2.1.4, verified by its algorithms (spec §6). The first
  review transcribed spec §6.3 and §6.4 and ran them against a reference tree for every
  inclusion index at sizes 1 to 69 and every pair of sizes below 70: valid proofs pass,
  tampered ones fail.
- **The old chain's head is leaf 0**, the bridge: `framed("mendari.log-bridge/1") ||
  framed(origin) || u64(seq) || framed(time) || head_hash`, the chain's last event when the
  migration opens the log (point 12), or 0, no time and 32 zero bytes for an empty chain. The
  first event leaf follows it as any event follows the one before: its `prev_hash` equals
  `head_hash`, its `seq` is greater and its time not earlier. So every daily checkpoint signed
  before the log still proves what it proved, and a rewrite of anything before the bridge breaks
  leaf 0 and every head after it.
- **Stored as C2SP tiles** (`tlog-tiles`, height 8): a full tile never changes, and a set of
  tiles is a static tree anyone can fetch and check. A partial tile has one row, replaced in
  the same write that widens it (spec §8; the plan's `log_tiles`).
- **Sizes** (proof lengths computed, `ceil(log2 n)`; JSON lengths measured):

  | Leaves | Inclusion proof | As a JSON array of base64 | Consistency (half to all) |
  |---|---|---|---|
  | 1,000 | 10 hashes, 320 B | 471 chars | 9 hashes |
  | 1,000,000 | 20 hashes, 640 B | 941 chars | 16 hashes |
  | 10,000,000 | 24 hashes, 768 B | 1,129 chars | 19 hashes |
  | 100,000,000 | 27 hashes, 864 B | 1,270 chars | 21 hashes |
  | 1,000,000,000 | 30 hashes, 960 B | 1,411 chars | 23 hashes |

  Tiles hold 32.1 MB of hashes a million leaves (32 B × 256/255, computed), 321 MB at ten
  million. Hashing a leaf and its share of nodes took 0.8 µs in Python (measured, load 30).

### 4. A signed head at every batch

- **The integrator.** A loop outside the chain's lock reads the events committed after the
  last leaf, checks that they link (point 1), assigns their leaves, extends the tiles by
  appending only, signs one head, and writes all of it.
  - **On Postgres**: one transaction on ADR-0038's `unchained` pool. Its opening, one round
    trip, takes `pg_try_advisory_xact_lock` on a key of the log's own (never the chain's: it
    waits for nothing and holds back no decision) and reads the new events, the last head and
    the right edge of the tiles; it then builds and signs in memory and sends its write with
    its `COMMIT` in one round trip. Three round trips with the pool's check, in the unit of
    `tests/baselines/round_trips.json` (recorded as `log.integrate`). An integrator that does
    not get the try-lock does nothing this turn, and reads nothing either: each read of the
    opening is conditioned on the lock (`set_config('mendari.log_turn', ...)`), so a loser's
    round trip returns empty rows. So one integration runs at a time in a deployment, however
    many processes or function instances race. A turn after one that found nothing first peeks,
    on a reader with no transaction id, at whether anything changed, and stops there if not.
  - **On SQLite**, where `unchained` is the database's one write lock, which every chained
    write also takes: the read is a snapshot (no lock), building and signing happen outside
    any transaction, and the write is a short `BEGIN IMMEDIATE` that first checks that the
    last leaf **and the last head's `(size, time)`** are the ones it read, else it writes
    nothing and starts again. Guarding on the last leaf alone would let a heartbeat (no new
    leaf) and a batch that both read one head each commit, the batch's head with an earlier
    time than the heartbeat's at a larger size; with the head in the guard the second writer
    starts again and computes its time from the first's head. A batch is at most
    4,096 events, so a catch-up after the signer was down holds that lock only for its writes;
    how long, at 1, 100 and 4,096 events, is measured by the plan's `bench_log.py`: 0.5, 2.1
    and 12.8 ms (p50; measured at a million leaves, load about 2, 2026-12-11; "What it costs").
  - **Built from what it walked, never from what it reads back.** An integrator walks the log
    once from the bridge (leaf 0), at most 65,536 leaves a turn (`CHECKED_A_TURN`), recomputing
    each leaf, its event's hash and the tiles, and checking each tile it rebuilds against the
    stored one; it then keeps, in memory, the right edge of the tree, each organization's last
    leaf and the keys introduced. Every later turn builds its leaves, `org_prev`, tiles and head
    from that memory alone, and holds the stored root at its size to the one it remembers. A
    row altered after it was walked, a stream's last leaf, a key leaf or a tile, is so never
    built upon: the stored root no longer matches and the turn refuses (`log.untrusted`). The
    walk costs about 20 µs a leaf, 21.5 s for a million leaves on Postgres (measured, load
    about 10), once for each process that starts, from the checkpoint below.
  - **The checkpoint of the walk** (`core/log/walked.py`, added on 2026-12-10, before any log
    was written). A site that restarts, and a hosted scheduled integration, which is a new
    process each run, would otherwise walk from leaf 0 every time: minutes at ten million
    leaves before anything is signed. So the integrator stores what it holds in memory at a
    size N (the last event, each stream's last leaf, the keys' leaves, the right edge of the
    tree, the origin and N) in one row, `log_walked`, as canonical bytes
    (`mendari.log-walked/1`) under an HMAC-SHA256 whose key is derived from the log's key's
    seed by HKDF-SHA256 with a label of its own: the log's key never signs it, a key does one
    job. It is written in the same write as a head, once the walk is `CHECKED_A_TURN` leaves
    past the one stored, so it adds no round trip and a process that starts walks at most
    about that many leaves before a turn that signs. A process takes the stored one where its
    MAC holds under the key it holds, it names this log's origin, N is no more than the log's
    size and the stored tiles hold its right edge at N, and walks from N; otherwise, or with
    no key, it walks from leaf 0 as before.
    - **What it lets whoever writes the database, holding no key, do: nothing but cost.** They
      cannot make or alter one (the MAC covers every byte, the origin among them). Deleting or
      altering it costs a walk from leaf 0. An older one of this log replayed is what an
      honest walk held at its size M, and is taken only where the stored tiles hold its right
      edge at M: that edge is the walked tree's (the hash resisting collisions), so its streams,
      keys and last event are that tree's, every head signed after it extends that tree, and
      the walk from M checks every later leaf against its event, the leaf before it and the
      stored tiles, as a walk from leaf 0 does, and ends with the same memory. What lies left
      of the edge below M (the full tiles, the leaf rows) is not read again: an alteration
      there after the walk is `mendari audit verify`'s to find, not the integrator's, and a
      process that resumes signs on over it (its heads verify once it is undone), where a walk
      from leaf 0 would have stopped (`log.untrusted`). It costs the leaves
      from M walked again, about 20 µs each, and nothing else. One from another database under
      the same key names another origin (each log has its own by default, point 12), or, with
      one origin set for both, a right edge the stored tiles do not hold (each leaf has a nonce
      of its own, so another history hashes otherwise); one of a size past the log is not
      taken: each costs a walk from leaf 0.
    - **After a rotation** the key the process holds is another: the MAC of the checkpoint
      before it no longer holds, and the next process walks from leaf 0 once, then writes its
      own. A keyless deployment signs nothing and writes none, so it walks from leaf 0 before
      its first head, as without a checkpoint.
  - **Fenced by the mark.** The opening reads the schema mark `FOR SHARE` on Postgres (in the
    guard on SQLite), and judges it as every open does (`WriterFenced`, `NotMigrated`): a newer
    release's migration, which takes that row for update, waits for a running turn and then
    fences every later one; an older integrator never writes into a newer log.
  - **The race rests on `log_leaves.leaf`**, unique and written in the same transaction: a
    second writer of the same indices rolls back whole; and, on SQLite, on the guard above.
    `log_heads` is keyed by `(size, time)`. The **previous committed head** is the one of
    greatest `(size, time)`. A heartbeat head (same size) is signed only with a time strictly
    later than the previous head's; where the time rule gives it no later time (the signer's
    clock not past the previous head's), the heartbeat is skipped that turn, so it never meets
    the key.
- **A head leaves only once it is committed.** Racing signers could each sign a head over
  different leaves (their nonces differ). A head is served, returned, printed or exported only
  after its row committed, and always as read back from `log_heads`; a signed head that lost
  its race is dropped in memory. A test races integrators and finds no uncommitted head
  observable anywhere (spec §7.1).
- **The signer ties the database to a head outside it.** Whoever can write the database but
  holds no key could alter tiles or leaves, and an honest integrator would then sign their
  fork. Before it signs, the integrator checks that the last committed head (greatest `(size,
  time)`) verifies, that the stored tiles at its size give its root, and that it **extends, by
  a consistency proof computed from those checked tiles, the newest head the integrator knows
  outside the database**: the last head it signed itself, which it keeps in memory while it
  runs, and the newest exported head, which it reads on start and at least once a minute (a
  site's `backups/log/checkpoint`; the hosted store's `checkpoint`). On any failure it signs
  nothing and alerts (`log.untrusted`). The new root is computed from the checked right edge
  and the new leaves only.
  - **What it leaves.** Whoever can write the database can roll back heads that were committed
    and not yet exported, with their leaves and tiles, while no integrator that signed them is
    running (a restart forgets them); the next integrator extends the exported head and signs
    over other leaves. Only a client holding one of the rolled-back heads catches that (spec
    §10.3, §12).
  - **The hosted service before phase 6** has no store, so nothing outside the database holds
    a head, and its scheduled integrator keeps nothing between runs: there the check is the
    head's signature and the tiles alone, and any rollback of heads is caught only by a client
    holding one. Stated in spec §12 and the threat model.
  - **After a keyless period** (no `MENDARI_LOG_KEY`, or a hold for the clock, below) the tiles
    past the last signed head were built with no head to check them against. Before the first
    head after it, the integrator recomputes those tiles from the leaves' entries (and each
    event leaf against its event's link, as point 1) and signs only if they are the stored
    ones.
- **A head's time.** The head's `time` is the latest of the signer's clock, the newest leaf it
  covers (converted to Unix milliseconds, spec §7.1) and the previous committed head's time.
  A leaf's time is the database's clock and a head's the signer's, and in the hosted service
  these are different machines; the rule keeps an honest head from ever reading as before a
  leaf it covers or before the head it extends.
  - **A clock that jumped.** A chained event's time never goes back (`clock.chain_timestamp`
    carries the time before it forward), so a database clock that jumps ahead and returns
    leaves every later event, and so every later head, at the jumped time until real time
    passes it; clients refuse a head more than 10 minutes ahead of their clock (spec §10.3
    step 2). Where the newest leaf or the previous head is more than 300,000 ms ahead of the
    signer's clock, the integrator **holds**: it builds the tree, signs nothing, and alerts
    (`log.clock`); heads resume once its clock is within the bound, the first covering
    everything since. Decisions go on and receipts stay pending, as with the signer down. It
    holds rather than signs because a head every client refuses proves nothing to anyone, and
    the alert is what an operator needs (spec §12).
- **When it runs.**
  - At a site and under `mendari serve`: a background thread every `MENDARI_LOG_BATCH_MS`
    (default 200; 50 to 1,000). **Settled by measurement** (`scripts/bench_log.py head`,
    2026-12-11, "What it costs"): at 200 ms a decision's commit is under a signed head in 116 to
    122 ms (p50) and 222 to 232 ms (p99) with the database 0, 1 and 5 ms away, at no cost in
    decisions a second against 1,000 ms; 50 ms brings p99 to 71 to 82 ms but takes 3 to 4% of
    the decisions a second where the database is near (0 and 1 ms), and 1,000 ms makes p99 a
    second for under 1% more. The default stays 200.
  - In the hosted service, which has no long-running process: a scheduled job, and a caller
    that sends `Prefer: wait` (point 5). Nothing else: no decision reads the log or waits for
    it, and no read is added to a decision's path. A receipt there can stay pending for up to
    the job's interval, which the platform's plan sets (Not decided here).
  - **As built (phase 2b, 2026-12-10).** The thread (`core/log/runner.py`, `LogRunner`) is the
    app's: made by `create_app`, started by the app's lifespan (so by `mendari serve` and any
    ASGI server that runs a lifespan) only where `MENDARI_LOG_KEY` is set, never on Vercel
    (`VERCEL` set), one a process. Without a key a server runs no integrator (the narrowest
    reading of "the tree is built and nothing signed": no head is signed either way, a thread
    turning every batch for no receipt would only add load and race the turns an operator or a
    test drives, and the first turns with a key make every leaf, 4,096 a turn). It starts a
    turn `MENDARI_LOG_BATCH_MS` after the last one ended, so turns never overlap, and the next
    at once while a turn says `more`; after a turn that signed it tells the app's `log_signal`,
    which a `Prefer: wait` request waits on. It signs a heartbeat when it has signed no head for
    an hour (`HEARTBEAT_S`), so while a server runs no head is more than an hour old, inside the
    day the daily job promises. It stops when the stop signal begins the drain (no turn starts
    after it; the one under way ends, its write committed whole or not at all) and at the
    lifespan's end, waited for at most 5 s. A turn that raises (a database that does not answer,
    a fence) is logged by its error's type and tried again at the next batch: nothing ends the
    thread but the stop.
  - **The hosted job** is `GET /api/internal/log` (`CRON_SECRET`, as the other scheduled routes,
    and its first read the store's mark): turns until none says `more`, for at most 240 s of the
    function's 300 (`LOG_RUN_S`), then a heartbeat; its run recorded for the System view (`log`),
    and what a turn says alerted as at a site. In 0.5.0 the job runs daily at 10:30 UTC.
    Phase 4 moves the authenticated GET jobs to Vercel Schedules. The log job runs every
    half hour so even 15 minutes of jitter leaves room for the registry's hourly heartbeat.
    A mounted registry with a key takes up to 45 seconds of the shared budget before
    the engine's turn. The registry also attempts one turn after each hosted publisher write.
  - **Alerts** (`MENDARI_ALERT_WEBHOOK`, critical, recorded and sent again as every alert, and
    a security log line with the specification's code, never more): `log.order`,
    `log.untrusted` and `log.clock` as a turn says them, and `log.lagging` when the oldest event
    no signed head covers was chained more than `MENDARI_LOG_LAG_ALERT_S` ago (300 by default,
    60 to 86,400; read once a minute, with the lag `/api/health` shows). Each once an episode:
    sent when it begins, and not again until a turn that ran did not say it (for the lag, until
    it fell under the bound), so a log that stays untrusted pages once, not five times a second.
  - **As built, after phase 2b's reviews (2026-12-10).**
    - A turn that raises, a batch that raises whole and a lag read that raises are each logged
      and tried again; none ends the thread. The lag is read after every batch, whatever its
      turns did, so turns that always raise still page `log.lagging` once the oldest unsigned
      event passes the bound.
    - The runner tells the signal after a batch that signed a head, and also after one whose
      turns saw a committed head newer than any it told of, so that where two engines share a
      database the waiters of the one that lost the race wake up as well (`Turn.seen`).
    - The runner writes `log.alive` (a `settings` row, outside the chain's lock, in a short
      transaction of its own) once a minute with the lag. `mendari log reopen` uses it (point 12).
    - The hosted job is listed among the System view's jobs (`log`) where it runs (Vercel with
      `CRON_SECRET`). A run that raises is alerted (`log.failed`, critical) before the error is
      recorded. The hosted default of `MENDARI_LOG_LAG_ALERT_S` was 90,000 s (25 hours)
      with the daily job. Phase 4 lowers it to 3,600 s. The maximum stays 172,800 s and
      a site's default stays 300 s.
  - **As built, after phase 2b's re-check (2026-12-11): one clock.** The chain's events are
    stamped by the database's clock, so the lag is that clock's time now (read in the statement
    that reads the lag) less the oldest unsigned event's, and `log.alive` is stamped with it and
    compared with it, read in the reopening's own first statement: an engine whose clock is off
    by minutes neither reports the log minutes behind (or never behind) nor lets a reopening
    through beside it. The comparison itself is made in Python on the two times the database
    gave. An engine's own clock still matters where a client compares with it, a head's time,
    and there `log.clock` holds a head that would be more than five minutes ahead of it, so a
    database clock far ahead of the engine's shows as `log.clock`, not as lag.
    - A scheduled integration that raises records its failed run first and then sends
      `log.failed`; an alert that cannot be sent is logged (`alert.unsent`, its error's type)
      and the run's own error is what the job raises.
- **The signer down.** Decisions go on: the integrator is not on their path. Readiness stays
  ready; `/api/health` details and the System view say how far the log is behind (events and
  seconds), and an alert fires past `MENDARI_LOG_LAG_ALERT_S` (300 by default). When the
  integrator comes back it integrates everything since, in order, in batches.
- **The format: a C2SP checkpoint in a C2SP signed note** (spec §7), not a JWS:
  - The program's statement 6 names C2SP's checkpoint, and outside witnesses (point 13)
    countersign C2SP checkpoints; a JWS head would need wrapping again for them.
  - The text is the origin, the size, the root and one line `time <unix ms>` (the registry's
    adds `recalls`, point 10). A `/1` verifier refuses any other line, so a head never says
    more than its verifier read.
  - An Ed25519 note is 234 to 237 bytes with a 31-byte origin (measured). Signing took 34 µs
    and verifying 100 µs (measured at load 30; 27 µs to sign at load 10).
- **ADR-0035 from `/1`:**
  - A signed note carries several signature lines over one text, so a second signature
    needs no new version.
  - What a verifier requires comes from its trust entry, never from the head: every key of
    the entry in force at the head's size must sign, and a line from a key it holds that fails
    is refused (spec §7.5). So stripping the ML-DSA-65 line from a head whose entry holds an
    ML-DSA-65 key fails, for every verifier that was shown that key's introduction: nobody without
    a key can take it out of the list ("Keys over time", below), and a verifier served only the
    list from before it is not protected by that key (spec §12).
  - **ML-DSA-65 is a Mendari-named key type** (spec §7.2), outside C2SP's assigned type
    bytes, until C2SP assigns one: its key id hashes the name `mendari-mldsa65`, not a type
    byte, so no verifier takes it for a C2SP-assigned type, and a C2SP verifier ignores its
    line as one from an unknown key. The note cap, 16 KiB with 4 lines, fits its line (about
    4,420 characters; its signature is 3,309 bytes, and took 411 µs to sign and 94 µs to
    verify, measured at load 30). Both verifiers check it from `/1` (point 9), as they must before
    any signer makes an ML-DSA-65 line (ADR-0035, verifiers before signers).
- **Keys over time** (spec §7.4). A trust entry is the origin, the log's kind, and one key per
  algorithm. A new key is brought in by an **introduction**, a signed note that names the tree size
  from which it governs (`from`), signed by every key of the entry before it **and by the new key**
  (proof of possession), and that commits to the entry it was made against, by the hash of that
  entry's origin, kind, `from` and keys (its line `after`). It replaces the entry's key of the same
  algorithm, or adds one of an algorithm the entry lacks. The integrator writes it into the log as a
  leaf of its own (`mendari.log-key-leaf/1`) at index `from - 1`, so the first head that covers it
  is the first the new entry signs, and a rogue introduction is as public as any head. A head of
  size below `from` is checked against the entry before it, and only those: a retired key can sign
  nothing that a verifier holding the introduction accepts for a later size.
  - **Why `after`** (added on 2026-12-10, before any log was written). Signatures alone let an
    introduction hold after any entry of the same keys. Once a key came back, or a companion of the
    other algorithm was added, someone with no key could leave an introduction out of the list and
    what was left still held: an honest signer looked like two (`fork`, which locks a client until a
    person clears it, with "evidence" of it), or the ML-DSA-65 key was never heard of and its line
    could be stripped. With `after`, the only lists that hold from the root are the signer's own,
    whole or cut at the end. The introduction names the entry and not the introduction before it, so
    that a verifier that starts from a later entry checks the next with what it holds.
  - **What it does not give.** A list cut at its end holds: it is an old list, and says nothing of
    its age. The export check is what brings a client the newest (point 6).
  - **How many.** A log takes 256 introductions in its life, in a key document of 4 MiB: a new key
    every month for 21 years. Past that nobody who holds its root could verify it, and the key leaf
    could not be taken back, so the signer refuses the one too many (spec §7.4).
- **The key** is its own, `MENDARI_LOG_KEY` (an Ed25519 seed in base64, as the checkpoint's),
  not the checkpoint's or the release key: a key signs one kind of statement. The site's
  installer makes it. Unset, the integrator still builds the tree and signs nothing; receipts
  stay pending, and the first head signed once a key is set covers everything before it. In
  the environment until E7 moves every key to a key manager. The engine holds it, so a
  compromised engine can sign anything; only heads exported out of its reach bind it (point
  6).
- **A rotation** (`mendari log rotate-key`, phase 2b) in three steps, as the release key's: set
  `MENDARI_LOG_NEXT_KEY` (a new seed) on every instance beside the key in force and restart them,
  so each holds both and signs with whichever is in force; run the command, which reads both from
  its environment as the server does and turns an integrator with the introduction asked for
  until a turn says it introduced it, or that the next key is in force already (a turn that says
  `more`, or lost its race, is not done: it turns again, for at most a minute); then set
  `MENDARI_LOG_KEY` to the next key, remove `MENDARI_LOG_NEXT_KEY` and restart. The introduction
  is the last leaf of the next batch and is signed by both keys; one the key document has no room
  for (256 introductions, 4 MiB, spec §7.4) is refused and nothing is written. An instance that
  holds only the old key once the new one is in force signs nothing (`log.untrusted`): the first
  step is what keeps the log signing through the rotation.
- **The daily checkpoint stays** (`mendari.checkpoint/1`), for the verifiers released before
  this record. The daily job also signs a head when no leaf came, so a head is never more than
  a day old.

### 5. A receipt with each decision

- **Which answers carry it.** The three plain-JSON decide routes gain one member, `receipt`
  (`mendari.log-receipt/1`, spec §9.1): `POST /api/agents/{namespace}/{name}/decide`,
  `POST /api/agents/{namespace}/{name}/fhir/decide` (which answers `{"decision", "task",
  "notice"}` as `/api/smart/decide` does, `server/decide_routes.py`) and
  `POST /api/smart/decide`. The build lists every route that answers a decision and a test
  holds the list. `POST /fhir/$decide` (FHIR resources) and CDS Hooks (cards) carry none in
  the body, whose form a standard fixes: their callers fetch it
  (`GET /api/log/receipts/{decision_id}`) and can check their decision's leaf and payload, not
  the answer.
- **Who may fetch a receipt.** Whoever may read the decision's audit record
  (`GET /api/audit/{decision_id}`, permission `read`, its organization's), which already shows
  every chained payload, `requested_by` included. A receipt shows nothing that route does not.
  - **As built, after phase 2b's reviews (2026-12-10).** The narrowest reading that lets a
    caller that cannot read the trail fetch its own receipt: the route takes the permission
    `receipt`, which every role that reads holds, and which a key scoped to deciding (`decide`)
    holds too. Such a caller gets the receipt of a decision its key requested (`requested_by`)
    and nothing more: no `?event=` (an effect receipt's event is read by those who read the
    trail), and the same `404` for another key's decision as for none. EHR launches and CDS
    clients hold credentials that are read only on `/api/smart/` and `/cds-services`, so they
    cannot be given the route: their organization's readers fetch the receipt (spec §9.1).
  - **The stream and the organization bundles are administrators' only** (`admin`), since they
    serve every leaf of the organization with its payload, its administrative events among them
    (its keys, people, approvals and holds), which a reader of its trail is not shown
    (`/api/audit/administrative` is `admin`'s); the tiles, heads, keys and consistency proofs,
    which hold hashes only, stay `read`'s. A `404`
    says whether the decision is unknown (`no such decision or event`) or was chained before
    the log was opened (`see log.reopened and mendari audit verify`).
- **It is pending at first.** The answer is never held back for the log. Its receipt says
  `pending` and names the event (`subject`, the decision's id, and `event_hash`, which the
  record's write computes), and carries the answer's salt and a URL. `GET` on the URL answers
  the full receipt once a head covers the leaf (`202` before). The record's write does not
  return `seq` today, and a pending receipt does not need it. On the `_recorded_already` path
  the answering try's `event_hash` is not the committed event's (the earlier try committed,
  over its own `prev_hash` and time), so that path reads back the committed `decision.created`
  event's `hash` with the record it already reads back, and the pending receipt names that
  one; the plan's cut-`COMMIT` test asserts it equals the leaf's. A caller that keeps the pending
  receipt checks that the full one names the same event (spec §10.2): an operator that
  rewrote `decision.created` before integration (its `record_sha256` or `org`, keeping
  `answer_sha256`) is caught by that.
- **`Prefer: wait=<seconds>`** (at most 5, a bound of this record's, within the request's own
  deadline): the answer carries the full receipt when a head covers the leaf within that
  time. The request does not integrate at a site: it waits for the background integrator
  (signalled in the process, else by polling `log_heads` on a reader). In the hosted service
  it runs the integrator itself under the try-lock, and where another holds it, polls. At most
  one integration is in flight in a process, so `Prefer: wait` callers never crowd the
  2-connection `unchained` pool.
  - **As built, after phase 2b's reviews (2026-12-10).** The three decide routes are `async`:
    the decision is made on the thread pool as before, and the wait is on the event loop
    (`Signal.changed`), after the request's model work slot is given back, so a waiting caller
    holds neither a slot nor a pool thread. The wait is waited only where this process signs:
    its runner is running and the drain has not begun. With no key, on Vercel, or in the drain
    the answer carries the pending receipt at once; a hosted request integrates nothing (see the
    phase 3 note below). A read
    of the log that fails while waiting (`Unavailable`, `LogRefused`) answers the pending
    receipt, never an error, as does an `Idempotency-Key` replay whose read fails: the decision
    is recorded, and the answer says so.
  - **As built, after phase 2b's re-check (2026-12-11).** The same holds for the two reads
    other than the log's made after the record on an answer's path. `/decide` signs its
    released actions' tokens from where each was proposed on the chain (`release_points`), a
    read after the commit: the record's write does not return `seq` (above), and making it
    return it would add work under the chain's lock, so the points are still read after it,
    tried again while busy as a read that answers kept work is (ADR-0029, `read_back`). Where
    that read still fails, the answer is given with its receipt and salt, and each released
    action whose token was not issued carries `release: null`; asking for the action again
    (`/actions`, the same name and arguments) judges the stops now and gives a fresh token, as
    after a replay's `not_replayed`. `POST /fhir/$decide` reads its Provenance back the same
    way; where that fails, its Bundle is answered without the Provenance, with an
    `OperationOutcome` issue (`information`, `incomplete`) naming
    `/fhir/Provenance?target=Task/{id}`. Neither changes the view: `release` is removed from
    it, and `$decide` has none. Before, either read's failure was a `503 PartlyDone` that lost
    the answer, its salt and the decision's id. The other routes (`/fhir/decide`, SMART, CDS
    Hooks) read nothing after the record but the log. The log's name a pending receipt carries is read when
    the app is made, and refreshed by each read of the log, so no answer reads the database
    for it.
  - **Phase 3 (2026-12-11): a hosted `Prefer: wait` stays pending.** A function of the hosted
    service answers the pending receipt at once, and integrates nothing for a request, for three
    reasons. A cold instance holds no walk of the log: before it signs it walks from the stored
    walk, up to `CHECKED_A_TURN` (65,536) leaves behind the tip, which a five-second wait does not
    cover. Each instance would take the log's lock and a turn's reads on the `unchained` pool,
    two connections that ADR-0038's budget gives no request, so many waiting callers on many
    instances would spend what the one scheduled integration is given. And the hosted service
    has no export yet (phase 6): an instance that integrated for a request would sign with
    nothing outside the database to hold it to (point 4's rollback window, unbounded there). The
    scheduled run integrates (`GET /api/internal/log`) and a caller fetches the full receipt
    from `url`; at a site, whose runner signs, the request waits as above.
- **What a full receipt holds:** the leaf's entry and index, its inclusion proof, the head, and
  the `decision.created` payload, which under every PHI mode holds only digests and ids. 2,073
  bytes at ten million leaves (measured: an Ed25519 head, a 31-byte origin, the organization
  `default`); 1,883 at a million and 2,359 at a billion. A verifier recomputes the chain's hash
  from the payload and the leaf, the leaf's hash, the inclusion and the head's signatures (spec
  §10.2), offline.
- **Under PHI mode `hash` too: a salted commitment to the answer.** `decision.created` gains
  `answer_sha256`, `H(framed("mendari.answer/1") || framed(salt) || framed(canonical(view)))`
  (83 more chained bytes, measured).
  - **`view`** is a named projection of what the route serves (spec §9.3): the decision object
    (for `/decide` the body less `outputs`, `notice`, `receipt` and `replay`; for `/fhir/decide`
    and `/api/smart/decide` the body's `decision` member), with every action's `release` token
    removed, beside the `outputs` the route serves (`{}` where it serves none). Release tokens
    are signed on their own, after the record; `notice` is a fixed text; `receipt` and `replay`
    are about the answer. Everything in the view is known from the decision's result before
    its record, so the core computes the commitment in `_prepared` (the route says whether it
    serves `outputs`).
  - **The salt** is 32 random bytes **drawn once per decision, before `retried`**, and reused
    on every try and every rebuild of it (a rebuilt decision's commitment is recomputed over
    its own view with the same salt). So a try whose cut `COMMIT` in fact committed is
    answered (`_recorded_already`) with the salt its record committed to. A caller MAY send
    its own salt (`Mendari-Answer-Salt`, 32 bytes in base64url, else `400`), and then holds
    it before the answer arrives. Such a salt MUST be random (32 bytes from a secure source),
    never reused for another decision, and resent unchanged with every retry under one
    `Idempotency-Key` (spec §9.3). Mendari keeps it nowhere, as a release token's (ADR-0037):
    no table, no log line.
  - **A replay** (ADR-0037) carries the original's receipt, without a salt, since Mendari
    keeps none. A caller that sent its own salt still holds it. With it the replayed answer
    proves C4 (point 7) only where the replay rebuilt the whole view (`replay.complete`);
    otherwise it proves the decision's leaf and its payload (C1, C3), not the answer.
  - The caller recomputes `answer_sha256` from the bytes it received (spec §3: each number's
    lexeme kept, so a JavaScript verifier hashes `1.0` as Python wrote it), and so checks that
    the log committed to exactly its answer, with nothing Mendari keeps to guess at. The
    program's trial ("issued, then verified with only what the caller holds") is the plan's
    `test_receipt_under_hash_mode`, run on the bytes served over HTTP.
- **Not E4's receipt.** E4's effect receipt is a runner's report that an effect ran, chained as
  an event (`POST /api/actions/{id}/receipt`). An inclusion receipt proves that an event is in
  a signed head; it proves an effect receipt's event as it proves a decision's
  (`GET /api/log/receipts/{decision_id}?event=<event hash>`). Different objects, different
  formats, different routes.

### 6. Heads where the operator cannot rewrite them, and a client that compares

- **At a site:** the jobs container, every minute and in its daily run, writes the newest head
  and the tiles and entry bundles behind it to `backups/log/` (spec §8), the default export:
  `heads.jsonl` is appended (when the size changed, and once a day) and never rewritten, full
  tiles never change. Each run verifies that the new head extends the last exported one, by
  proof (statement 6's job), and alerts otherwise. `mendari log verify --dir backups/log` (and
  the second verifier, point 9) checks the folder alone, on another machine, with no database
  (spec §10.4). As an option, the guide shows how to send the jobs container's output, which
  prints each head line, to the host's system log (compose logging driver `journald` or
  `syslog`).
  - **As built (phase 3, 2026-12-11).** The engine runs as another user than the jobs and
    cannot write `backups/`, and the jobs container (the database's image) has no Python: so
    `jobs.sh log` posts the folder's last line of `heads.jsonl` and its `log-keys.json` to the
    engine (`POST /api/internal/log/export`, the jobs' secret), which reads its newest head,
    keys, tiles and bundles in one snapshot, checks before anything that the head extends that
    line's and that every entry it sends hashes to its tile (`core/log/export.py`), and answers
    a tar of what the folder lacks (each level's tiles from the one the last size ended in,
    the bundles from the last one) with a `result` line. The jobs write it in the spec's order
    (§8.2), refusing a file that is there with other bytes, and say each appended head's line;
    a refusal is said, alerted by the engine once an episode (`log.export`), and turns the jobs
    container unhealthy (`.log-status`) until an export passes. The line the jobs sent, once
    it verifies by the log's keys, is the head the server's integrator holds the log to
    (point 4: `exported`), so an engine restarted on a database rolled back behind the export
    signs nothing over it once the next minute's export has run. After a restore (point 12)
    the folder holds another log's heads: the engine says so (`another-log`) and the jobs keep
    it beside, as `backups/log-before-<time>`, and begin a new one. `mendari log export --dir`
    writes the same folder from a command line, `mendari log verify --dir` checks one with
    `mendari.log_format` alone, and `mendari log head` prints the newest head (or, `--entry`,
    the root trust entry both verifiers take).
  - **After phase 3's two reviews (2026-12-11).** The log's name and its first key are read from
    the database, so a database-only writer could rename the log and sign with a key of its own,
    and the export would have set the folder aside as after a restore. The export now holds the
    database's name to the one the engine is configured with (`MENDARI_LOG_ORIGIN`, outside the
    database): another is `origin`, refused and alerted like any refusal; a folder of another
    log's is set apart only beside a database named as configured (a restore, once the name
    `mendari log reopen` printed is set, as `mendari-site restore` does), and said on the jobs'
    error output; with no name configured it is refused. The folder reaches the disk in the format's order (`sync` after the tiles and
    keys, after the line, after `checkpoint`), and what a crash or a full disk leaves (a torn last
    line, a file cut short) is said as such, with the runbook's repair, never as a refused export,
    and never cut by the jobs. The export's lock names its holder: one gone with its container is
    taken at once, any other only past twice the export's patience. The off-machine copy the
    guide shows refuses a `heads.jsonl` that does not extend the copy's. The client keeps a log
    under one trust entry per state file (another is `another_entry`, and changes nothing),
    refuses a receipt or a pending receipt of another decision or log, keeps a replay's first
    commitment, bounds what it keeps (1,000 pending receipts; with no export, two waiting heads)
    and what it reads of an export (each file's cap, `https://` only), and never loses an answer
    the engine recorded: what goes wrong keeping its receipt is `Answer.log_failure`. After the
    re-check of those fixes: a receipt refused for what the engine sent, or dropped past the cap
    (`Answer.log_dropped`), refuses that decision's later checks, never lets them pass without
    it; nothing is kept under an entry before a head verifies by it (the first `decide` checks
    the head); every read of the log stops at its cap and at the client's timeout in all; clients
    sharing the file ask a step again when another kept a head between its proof and the step;
    and the off-machine copy installs nothing before the night's folder, staged beside it, has
    passed every check.
- **In the hosted service:** the same tiles and heads, and each organization's entries apart
  (spec §8.2), go to a write-once object store: retention locked in compliance mode for 6
  years, versioning on, in an account apart from the deployment's. Each successful scheduled run exports
  committed heads in order, including heartbeats. A backlog or storage failure can extend
  the gap. Measure it independently before claiming a bound.
  The owner selected AWS S3 Object Lock for the archive on 2026-12-12. Neon remains
  the application database. The phase 6 [archive procedure](../operations/log-export.md#hosted-archive-on-s3)
  specifies bootstrap, progress receipts, retention, incident handling and recovery.
  Live acceptance remains separate from synthetic verification.
  - **Who reads it** (spec §8.2). Public, and listable: `tile/` (hashes only), `heads/`,
    `checkpoint`, `log-keys.json` and the root entry. An organization's bundles are readable
    by that organization only, by credentials scoped to its prefix or, where the provider
    cannot scope reads, sealed under a key only it and the deployment hold (which, with the
    provider, in phase 6); `org/` is listed to no reader. The path names an opaque bundle id
    drawn at random and told only to the organization, never its id, so the store shows no
    one which organizations a deployment serves, nor how many.
- **A client compares what it was served with what was exported.** `mendari.client` keeps, for
  each origin, the last head it accepted and checks each new one against it by a consistency
  proof (spec §10.3). It also fetches, at least once an hour, the newest head and the
  `log-keys.json` beside it from the export directly, from one snapshot (the hosted store's
  public read; a site's export where the site publishes it), not through the engine's API,
  and checks that the head and its own last head are consistent (the proof from the engine,
  the roots from both sides). An export behind the client's head is only checked for a fork.
  - **`stale_export` counts from what the client received.** For each head it accepts with a
    new size the client keeps that size and its own clock at the time; any such head older
    than an hour by that clock that no exported head covers is `stale_export` (so a clock that
    was ahead and then set right puts the report off by as much). Checking only
    the last head kept would never fire for a client that keeps receiving heads, since each
    one replaces the last: an operator could serve it a fork that starts after the exported
    size and never export past that size.
  - **Keys from the export.** The client applies introductions taken from the export's
    `log-keys.json`, or checks any it took from the engine against that list at the next export
    check, and keeps those it accepted: a key an accepted introduction replaced counts for nothing
    after its `from`, and two lists of introductions that both hold and of which neither extends the
    other are `fork`: only a key of the log makes the second. A list someone altered without one
    does not hold (`keys`), and changes nothing the client keeps. So a thief of a retired key cannot
    introduce a key of its own to a client whose last head predates the rotation, once that client
    has seen the export's list.
  - Two heads shown to be two histories are `fork`, and the client keeps both notes, the
    consistency proof that shows it, where their sizes differ, and the introductions it held, by
    which anyone with the trust entry verifies heads signed since a key was replaced: a proof that
    the signer showed two histories. It then answers `fork` to everything from that origin (a receipt, an export
    check, a pull), before any other check, until a person clears it.
    A consistency proof is not signed, so one that only fails refuses the head it came with
    (`consistency`) and can be fetched again: nobody without a key can lock a client out of an
    honest log (spec §10.3). So the locked store acts as a weak
  witness: an operator that keeps one organization on its own fork must also export that
  fork, which every other organization's client then finds.
- **Where a client's trust entry comes from.** Configuration, or for the hosted service the
  root entry published in the locked store; never the engine's API on first use. A registry
  is the exception that already exists: a client pins its acceptance key on first use (point
  10).
- **What that buys, honestly.** A head in `backups/log/` cannot be rewritten by whoever can
  write only the database; whoever is root on the machine can rewrite both. A copy off the
  machine (E6: "a backup counts once it is off the machine"), a copy an auditor took, or an
  outside witness (point 13) is what holds against the machine's owner.

### 7. What stays provable after an erasure, a purge or a key destroyed

The claims are: (C1) an event's leaf is in a head; (C2) heads are consistent; (C3) an event's
payload is what was chained; (C4) a caller's answer is what was committed; (C5) a record is
what its digest says; (C6) an organization's stream is complete; (C7) the order of events.

| Case | What goes | C1, C2, C6, C7 | C3 | C4 | C5 |
|---|---|---|---|---|---|
| An input erased (`encrypt`), or never kept (`hash`) | the sealed input | hold | holds | holds where the caller kept answer and salt | holds: the record never holds the input outside `off` |
| A retention purge | sealed inputs and notes past the period | hold | holds | as above | holds |
| An organization's key destroyed (E7) | the ability to open what it sealed | hold | holds | as above | holds |
| A note erased | the note and its salt | hold | holds: `note_ref` is a commitment, and with its salt gone it opens to nothing | as above | holds |
| A hold's reason that names a person | nothing can go today: the reason and `set_by` are in the chained payload | hold | holds | n/a | n/a |

- **No claim needs erased data**, so none is dropped. The log adds nothing erasable: no leaf
  holds a payload, nonces make leaf hashes unguessable, and the hosted store keeps entries,
  never payloads.
- **Under PHI mode `off` an input inside the record cannot be erased**, as today: the record's
  digest is chained.
- **A payload in the clear stays in the chain.** The log does not make a hold's reason
  erasable. It makes a later redaction possible at a stated cost: a leaf binds `event_hash`,
  not the payload, so a payload replaced by a tombstone (its stored `hash` kept) would fail C3
  for that one event and leave every leaf, head and later event intact. Whether to redact is
  E7's inventory's to decide.
- **The caller's salt** is the caller's: lost, C4 is lost for that decision, and C1 holds.

### 8. Who distrusts whom

| Form | Who checks | Whom they do not trust | What they hold | What the log gives them | What it cannot |
|---|---|---|---|---|---|
| Site | The hospital's compliance or audit | Someone who can write the database but not the host | `backups/log/` | A rewrite, cut, fork, reorder, drop or backdate of anything an exported head covers is found from the folder alone | Root on the machine rewrites both, unless a copy is off it |
| Site | The hospital | A compromised engine | `backups/log/`, copies off the machine | The engine holds the log's key and can sign a fork, but cannot unexport a head: whatever it signs later must extend what was exported | Anything in the window before the next export |
| Site | The hospital | The software (Mendari's own verifier) | The specification, the vectors | A verifier that shares no code with the engine (point 9) | — |
| Site | A regulator or outside auditor | The hospital | A head the hospital handed over earlier | Every later head must extend it | Nothing between handovers, until witnesses |
| Hosted | An organization | The operator | Receipts, the last head its client saw, the locked store's heads, its own payloads | Its decisions are in the heads; its stream is complete against any change after its head (point 1); a fork it is shown is found when its client compares with the locked store, at least hourly | Events mislabelled at integration, for a client that does not check payloads; the deployment's own stream; a fork exported to no one, until witnesses |
| Hosted | An organization | Other organizations | Its own entries | Nothing of theirs but the shared count | The shared count, at each of its own events (point 2) |
| Hosted | The operator | An insider with database access | The locked store | A rewrite after integration is found; the integrator refuses to sign over altered tiles, or over a tree that does not extend the newest exported head (point 4) | The window before integration; heads committed and not yet exported, and before phase 6 every head, rolled back with no integrator holding them (spec §12) |
| Registry | A site pulling an agent | The registry's operator | Its pinned key, its last head | The pulled archive is the one published, consistency, a head at most 6 hours old, the recalled set the head commits to | A recall hidden by a fork shown only to it, until two clients or a witness compare heads |
| Registry | A publisher | The registry's operator | Its namespace's entries | Its namespace's stream is complete (point 10) | — |

Patients do not verify the log, and nothing in a leaf is theirs.

### 9. A second verifier, in TypeScript, sharing no code

- **Where.** `verifiers/log/`, its own package: TypeScript compiled by `tsc`, Node 24 as the hub,
  SHA-256 and Ed25519 from WebCrypto, which Node 24 and current browsers provide, and one runtime
  dependency, for ML-DSA-65.
- **ML-DSA-65 is `@noble/post-quantum`'s** (0.7.1, MIT; chosen on 2026-12-10), pinned with the
  three packages of the same author it brings, and imported by one module of `src/`. It gives every
  answer of Wycheproof's and NIST's ML-DSA-65 verification tests, the same code runs in Node and in a
  browser, and it shares nothing with the Python verifier's OpenSSL. It is **not independently
  audited**, as it says itself; a verifier handles no secret, so what is asked of it is to be right,
  and not to be constant in time. Over: WebCrypto's own ML-DSA-65, which needs no dependency and gave the same
  answers in Node 24 and in Chromium, but which Node calls experimental and has only from 24.7, built
  with OpenSSL 3.5 or later: elsewhere such a log could not be checked. It takes the library's place
  once Node calls it stable.
- **No shared code.** It is written from `docs/spec/log.md` alone, by an engineer who did not
  write the first. A test fails if any of its files reads a file outside its folder but
  `tests/vectors/log/`, and if the first verifier's module is named in it. The vectors are
  the only thing the two share.
- **What it implements:** every algorithm of spec §10, the canonical JSON of §3 with its own
  lexeme-keeping parser, and the client state of §10.3. `event.payload` travels as a string,
  so recomputing `event_hash` needs no JSON parsing; the parser is needed only for an answer's
  commitment and for reading a payload's `org`, which keeps its surface small. A command line
  (`verify-dir`, `verify-receipt`) and an ES module.
- **What CI runs.** Today the job `log-verifiers` runs the TypeScript verifier over every vector,
  the tamper corpus included, in Node and then, the same compiled module, in Chromium, which is what
  the program asks ("also runs in a browser"); the Python verifier runs over the same vectors in the
  test suite. Once the engine writes a log, the job also has it build one on SQLite and on Postgres,
  export it and make receipts under each PHI mode, and both verifiers check them and must agree. The
  first verifier is `mendari/log_format.py`, standalone as `release_format.py` is: standard library
  and pyca/cryptography only, held by an import contract, and measured by mutation with the gate
  code (`[tool.mutmut]`).
- **Not in the console.** The console does not check receipts in E5. The operator's server
  serves both the page and the code that would check it, and can clear what the browser kept,
  so a check there adds no assurance against the operator; it would also put a build artifact
  into a dashboard that has no build step.

### 10. The registry the same

**The opening and visibility decision for 0.5.1 (2026-12-12).** Two independent design reviews
examined existing publications, recalls, deletions, claims and clients. The registry keeps
the old head as its bridge and appends the public statements defined in spec §10.6 in
the migration transaction, under the new writer fence. Replaying from genesis would
break the bridge rule. Old immutable chains can also contain non-monotonic times and
withdrawals of versions no new leaf can name, even after the operator deletes a version.
The original hash chain and earlier signed checkpoints remain verifiable.

Private submissions and recalls retain their audit details. Only the public statements
of listed versions enter the pull protocol. A deletion also withdraws a version, exactly
once. A pending version and its recall stay private until approval. The registry checks
the original chained record and its immutable row before issuing an opening or approval
statement. A statement binds that row by `source_sha256`, never by a new `row` member
that could vouch for a change to it. Integration may take several turns, but a signed
head offered for a pull must cover the withdrawals visible when it is made. A receipt
names the particular heartbeat as well as its size. No change to the leaf encoding,
the proof algorithms, or either verifier's acceptance rules is needed.

The reporting site's ticket and report identify the evaluated version by
`site_agent` and `version` in new private event payloads. They name no publisher
stream under §4. This keeps the site's organization and ticket evidence in the
registry's own stream. A publisher still verifies its entire namespace walk,
without a redaction that would break the event hash. Historical events behind
the bridge retain their original bytes.

- **The registry's chain gets its own log:** leaves `mendari.registry-log-leaf/1` whose stream
  is the namespace (a publisher proves its namespace's history is complete): the stream key
  spec §4 computes from the payload's `namespace` or `agent`, or a `namespace:` subject, never
  the payload's `org`, which names the organization that claims the namespace or is `null`;
  its own origin, its own key (`MENDARI_REGISTRY_LOG_KEY`), heads signed after its writes and
  at least hourly (a scheduled job in the root `vercel.json`, where the registry runs) so a
  fresh one always exists.
- **Separate identities in a shared database.** Opening either log with a configured
  identity checks the other log's name, first public key and introductions. A
  registry records the public acceptance key as `log.acceptance` when configured,
  even while log signing is off. This key must also differ from both the current
  and next engine key. With log signing configured the registry records its
  chosen public log key and public acceptance key as `log.expected`. This
  records intent only. If the
  registry enables signing later, its first signed head commits that pair
  in the same transaction as its root introduction. Once rooted, the registry
  requires both the original pair and the signed `log.root-introduction`.
  A reader cannot recreate missing evidence with its current keys. The first
  head and its introduction still require the configured signers. A shipped
  root must match the original key, including when the first signing turn runs
  in a later process. Check the other store again before the first signature
  or a rotation. On Postgres the two logs try a common transaction lock in
  the active schema before reading each other's public history. The schema
  OID keeps independent installations in one database from contending for
  the same identity lock. The schema opening
  takes that lock in its existing round trip and only requires it for creation
  or migration. SQLite rechecks the choice inside its write transaction. A busy
  lock defers work. Ordinary log turns retain their independent locks.
- **The recalled set in every head.** The registry's head has a `recalls` line: the hash of the
  sorted list of every recalled version with its `agent.yanked` event's hash, up to that head
  (spec §10.6). A version is recalled at most once and nothing un-recalls one (the registry
  refuses a second recall, `hub/registry.py`), so the set only grows. A recall of a subject that
  is no version in the spec's form would make every client refuse the list for good: releases up to
  0.4.2 took a version in another script's digits, so the log opens only where no such version is
  left to recall (the plan, phase 4), and a log that holds such a recall is refused (spec §10.4
  step 6). `agent.yanked` is the public withdrawal statement of §10.6. Its source
  is the private recall or deletion. The list is served beside the head
  (`GET /v1/log/recalls`).
- **What the client checks on every pull:** the registry's key document, where it serves one,
  before the head, so that the first pull after a key is replaced passes; the head's signatures
  against the entry it trusts for that registry; its age, at most 6 hours by default
  (`MENDARI_REGISTRY_MAX_HEAD_AGE_S`, which a site may set lower, to 5 minutes at least) and no more
  than 10 minutes ahead of the client's clock; consistency with the last head it kept; the recalled
  list against the head's hash, refusing a recalled version whatever else the registry says; and the
  receipt of the version's `agent.published` event, **with its payload**, whose `agent`, `version`,
  `archive_sha256` and `digest` must be those of the archive the client downloaded and
  computed (`artifact`). Inclusion of some published leaf is not enough: the leaf must be the
  archive's.
- **The program's trial.** A recorded registry served forked, rolled back, and with a recall
  withheld:
  - a fork against the client's last head fails consistency;
  - a rollback is a smaller head;
  - a recall withheld by a stale head fails its age;
  - a recall withheld by a fresh head whose `recalls` line leaves it out is a signed statement
    that the leaves disprove: anyone holding the registry's entries recomputes the set from the
    `subject` and the `event_hash` of its `agent.yanked` leaves, and the check of a whole export
    does so for every head (`recalls`, spec §10.4 step 7);
  - another archive served under a valid receipt fails `artifact`.
  The client alone does not catch a recall hidden by a fork shown only to it; two clients or a
  witness comparing heads do. Stated, not hidden.
- **How a client comes to trust the registry's log key.** The registry's key list gains the log
  key as ADR-0035's step 3 foresees (`mendari.registry-keys/2`) for the registry Mendari ships
  the key of. A registry pinned on first use holds only its acceptance key, so it serves a root
  introduction of its log (`mendari.log-root/1`, spec §7.4), signed by that key, and the client
  takes the log's first trust entry from it.
- **Entries of public kinds** (namespaces, agents, keys, evaluations, recalls: what the registry
  already shows) are public; others are served to the namespace's members.
- **Clients and registries across versions.** Without prior log trust, a client can pull
  with a warning from a registry that has never served a log. Once the client has a shipped
  log root or has learned a registry's log key, it requires the signed history. This applies
  to the first pull from the hosted registry with the 0.5.1 client. A 0.5.0 client ignores
  the log. Upgrade the registry, verify the migration and observe a scheduled idle heartbeat
  [before distributing the pinned client](../operations/upgrades.md#from-050-to-051).

### 11. What it costs, and what it yields

See the section of that name below.

### 12. Migration and marks (ADR-0028)

- **The engine's mark rises to `mendari-engine/5`.** It changes tables (new: `log_leaves` with
  leaf, seq, org, org_prev and nonce; `log_tiles`; `log_heads`; `log_walked`, the checkpoint of
  the walk, point 4; a `settings` row `log.origin`) and a payload (`decision.created` gains
  `answer_sha256`). The pin (`tests/pins/mendari-engine-5.json`) records both. One event kind is
  added, `log.reopened` (below, phase 2b, before any release held `/5`); a key leaf is the log's
  own, not a chained event.
- **The registry's mark rises to `mendari-registry/4`** (its own log tables and settings).
- **The migration** (`mendari migrate`, a named step, ADR-0038's DDL exemption) creates the
  tables, fixes the origin, and writes the bridge from the chain's head as it reads it in the
  same exclusive session. The integrator starts at the first event after it.
  - **The origin** is `MENDARI_LOG_ORIGIN` where it is set, else `<host>/mendari/log/<8 hex>`
    of `MENDARI_PUBLIC_URL` (of `localhost` without it), the 8 lowercase hexadecimal digits
    drawn at random by the migration (added on 2026-12-10): two databases migrated with the same
    settings, a staging made from a backup of production taken before the log and production,
    never share a log's name by default, nor so a head, a receipt or a checkpoint of the walk.
    A copy restored from a backup taken after the log opened keeps the origin with the rest of
    the database: it must never be given that log's key (incident runbook, Starting over).
  - **An organization's id no leaf can hold** (added on 2026-12-10): past 255 bytes of UTF-8,
    or holding U+0000 or a lone surrogate (spec §5.1, `log_format.leaf_text`, which
    `tenancy.fits` applies where an id comes in). Claims mode took any id before this
    release. The events chained before the migration never become leaves (they are behind the
    bridge), but every event chained about such an organization after it (a review's
    resolution, feedback, a retention purge, a key's revocation) would be refused by the chain,
    which could then never record them. The migration counts the events that name one and
    refuses, naming how many and how long the first id is, never the id, and changes nothing
    (docs/operations/upgrades.md says what to do).
- **A new log on a restored database** (`mendari log reopen`, added in phase 2b, 2026-12-10). A
  database restored from a backup goes back with its log: the heads signed after the backup cover
  events the restored chain no longer holds, so a head signed again at one of their sizes is a
  second head of one log (the incident runbook). The command opens a log of a new name on it as
  the migration opens one, on a database at `/5`:
  - in one exclusive session under the chain's lock, and on Postgres the log's own lock as well,
    tried and never waited for (as built: waiting for it under the chain's lock would wait for an
    integrator's turn, which holds it outside that lock, invariant W), so that a turn under way
    refuses the command at once, run as it is with the engines stopped (on SQLite the turn's
    write finds the origin changed and drops what it built): every row of the log goes
    (leaves, tiles, heads, the checkpoint of the walk, the first key written down), the new
    origin is fixed, the bridge names the chain's last event, and `log.reopened` is chained
    after it, the deployment's own event (the old origin, its leaves, the newest head's size, the
    new origin, who), so it is the new log's first event leaf and the new log says which it
    replaced;
  - as built, eleven statements under the lock, each its own round trip (on Postgres the log's
    own lock tried; the name and size read; the four tables and two settings deleted; the new name
    and the bridge written; the chain's head read and `log.reopened` inserted), listed in
    `LOCK_EXEMPTIONS` as the migration's are. The design said three; one list of writes
    (ADR-0038, point 2) cannot delete a table's rows by a predicate and write a row of that table
    again, and this operator's command, run with the engines stopped, holds no request's lock,
    so the plain statements were kept rather than a list built around that rule;
  - refused without its confirmation (`--new-log`), for the origin in force (the new one is
    `MENDARI_LOG_ORIGIN` where set, else a default drawn anew, as the migration draws one), and
    on a database whose log is not open (an older mark: migrate it);
  - nothing chained is rewritten: every event before the new bridge stays in the chain, and
    `audit verify` checks it as before; the old log is then what was exported of it and the
    event that names it;
  - the key may stay: each head names its log, and a key's name is its log's origin, so nothing
    the new log signs verifies as the old one's (a key that may have leaked is rotated apart);
  - a running integrator holds the old log in memory and refuses the new one (`log.untrusted`,
    `rolled_back`) until it restarts, so the command is run with the engines stopped, as a
    restore leaves them.
  - **As built, after phase 2b's reviews (2026-12-10).**
    - **The log's name is held outside the database too.** An engine with a key signs only the
      log its `MENDARI_LOG_ORIGIN` names: where the database names another, or the setting is
      unset, a turn writes nothing and says `log.untrusted`, and decisions go on. Otherwise
      whoever writes the database alone could rename its log (by `reopen`, or by hand) and have
      the key sign it under a name of their choosing once the engines restarted. What it does
      not close: a database-only writer who keeps the name and wipes the log back to an earlier
      size still gets a fresh engine to sign a new history under the honest name; that is the
      rollback window point 4 states ("What it leaves"), closed only by a head held outside
      the database. The installer writes the name with the key (`mendari-site upgrade` adds
      both where an older `.env` lacks them, before the new version migrates), the reopening
      prints the line to set, and a site's restore records it in `.env`.
    - **As built, after phase 2b's re-check (2026-12-11): a key without a name stops the
      server.** The reviews' reading (the setting's absence stops signing, not the server) left
      a deployment with the key and no name signing nothing while its health said `signing`
      and the System view `ok`. `settings.log_settings` now refuses `MENDARI_LOG_KEY` without
      `MENDARI_LOG_ORIGIN`, saying to set the name before the upgrade that opens the log (its
      migration names the log from it), or, for a log already open, to the name its database
      holds. The integrator's own refusal of a log named otherwise stays, for a caller that
      builds one without the settings. The hosted deployment sets both before the release that
      opens its log.
    - **No log is opened twice under one name** (the same re-check). A name `.env` keeps
      outlives a rollback across the log's migration (a restore under the version before, which
      opens no log), and the next upgrade would open a second log under that name and key: two
      histories one key signs. So `mendari migrate --check` (`python -m mendari.install`) says
      when this version opens the log (no engine store yet, or one before `/5`), the site's
      upgrade then draws the name anew before the migration (`added --fresh-origin`), and a
      restore that leaves a database with no log takes the name out of `.env`, so that a newer
      engine refuses to start on it until an upgrade names a new log.
    - **Refused beside a running engine.** The command is refused while `log.alive` is within
      180 s (`ALIVE_S`), unless `--engines-stopped` says every engine is stopped (a restore
      stops them first, and so says it).
    - **`log_leaves.org_n`**, an organization's place in its own stream, is written by the
      integrator with the leaf (and kept in the walk's checkpoint) so that an organization's
      bundles are read by place through an index (`log_leaves_org_n`), not counted and skipped.
      It is a serving index: nothing checked rests on it, a bundle whose places do not match is
      refused (`tiles`), and `audit verify` does not check it.
- **Only additions.** Nothing chained is rewritten; every event before the bridge hashes as
  before; `audit verify` keeps its checks and adds one: each leaf against its event (`seq`,
  `time`, `subject`, `kind`, `prev_hash`, `hash`, and `org` against the stream key of its
  payload and subject, spec §4: the payload's `org` on the engine's log, the namespace on the
  registry's).
- **Older engines** are fenced by the mark (`WriterFenced`), as for every raise. The
  fence is tested against each release the suite runs (`tests/support/older.py`, `RELEASES`),
  0.4.0, 0.4.1 and 0.4.2 among them (0.4.2 joined them with 0.5.0). Going back past the raise is a restore of the backup the upgrade made, as
  for every raise.
- **Older verifiers.** A 0.4.x release refuses to open a `/5` database (a mark naming a newer
  schema, `core/db.py`), so its `audit verify` never reads one. What stays checkable with a
  0.4.x release is what it signed: the daily checkpoints (`mendari.checkpoint/1`), offline.

### 13. What is deliberately out

- **Outside witnesses countersigning heads** (C2SP `tlog-witness`, `tlog-cosignature`). They are
  what catches a fork shown to one party only, and they come after this record. Whether a
  witness accepts heads with Mendari's extension lines is checked then.
- **A verifiable map of each organization's last leaf in every head**, which would prove "all
  of this decision's events up to this head" at the head itself (point 1). Alternatives.
- **Padding against volume** (point 2). Alternatives.
- **Requiring a receipt before automating** (a hold while the log lags past a bound). It would
  change decisions, and no wave of the program changes a decision.
- **Checking receipts in the console** (point 9).
- **Redacting a chained payload** (point 7): E7.
- **Keys in a key manager**: E7, for the log's key as for the others.
- **Replaying a decision from its record**: E6.

## Defaults settled

Each was settled for this revision; each names what it was chosen over.

1. **One tree per deployment** (point 2), argued from the one order across organizations, with
   the volume leak stated at its true resolution, each of an organization's own events. Over:
   a tree for each organization, which hides volume and gives up that order.
2. **The ML-DSA-65 key is a Mendari-named key type** outside C2SP's assigned space until C2SP
   assigns one; both verifiers accept it (point 4). Over: a type byte taken from C2SP's space ahead
   of an assignment.
3. **Hosted heads go to a write-once object store** with a compliance-mode retention lock of 6
   years and versioning; the provider is open, and nothing in phases 0 to 3 depends on it
   (point 6). Over: a store chosen now, or retention left open.
4. **The hosted integrator runs from a scheduled job**, single-flight on a log-only
   `pg_try_advisory_xact_lock`; a `Prefer: wait` caller is answered the pending receipt at once
   (phase 3: point 5's note), and a receipt may stay pending up to the job's interval; no read is added to a decision's path (point 4). Over: the request whose
   commit finds an old head integrating, which costs every decision a read and can make one
   wait.
5. **Requiring a receipt before automating is out of E5** (point 13). Over: a policy hold while
   the log lags, which would change decisions.
6. **Registry pulls refuse a head older than 6 hours by default**, configurable lower; the
   registry signs heads at least hourly (point 10). Over: 24 hours, which left a recall hidden
   for a day.
7. **A site's export is the backups folder**; the host's system log is a documented option
   (point 6). Over: requiring a logging driver change at every site.
8. **`mendari/log_format.py` joins the mutation-testing scope** with `core/policy.py`,
   `core/spec.py` and `core/workflow_runs.py` (point 9). Over: tests and vectors alone for the
   verifier.
9. **The console does not check receipts** (point 9). Over: a check in the browser that, served
   by the operator, adds no assurance against the operator, at the cost of a build artifact.
10. **The answer's salt is drawn once per decision, before `retried`**, reused on every try, and
    may be supplied by the caller in a header (point 5). Over: a salt drawn on each try, which
    fails an honest decision exactly when its record was retried.
11. **A signer holds rather than signs a head more than 5 minutes ahead of its own clock**
    (point 4, a clock that jumped), and alerts `log.clock`. Over: signing it, which gives
    heads every client refuses for `time` (10 minutes' tolerance) and binds every later head
    to the jumped time all the same.

## What it costs, and what it yields

**What it costs, per decision** (4.31 events in the demo):

| Item | Cost | How known |
|---|---|---|
| Statements under the chain's lock | 0 more on Postgres (ADR-0038's one stays one); the lock ratchet does not move. On SQLite the integrator's short write a batch takes the database's write lock, as every write there does | design; held by `tests/test_log_lock.py` |
| Round trips of a decision's route | 0 more: `decide/open/off/AUTO` stays 15 and `decide/signed-in/encrypt/AUTO` 19, each 1 statement under the lock (`tests/baselines/round_trips.json`); a `Prefer: wait` caller adds its wait's reads | design; recorded as `decide.prefer_wait` |
| `/api/health` | one more read for the log's lag (`health/open/off` 7 and `health/signed-in/encrypt` 11 today) | recorded when built |
| The commitment, made before the lock | one SHA-256 over the view, and 32 random bytes once a decision | design |
| Chained bytes | 83 (`answer_sha256` in `decision.created`'s payload: 100 bytes become 183) | measured |
| Log rows, SQLite | 77 B a leaf (`log_leaves` 41.1, its `(org, leaf)` index 22.5, its `seq` index 13.5): 332 B a decision; tiles 32.1 B a leaf: 138 B a decision. 470 B in all, 17% of `audit_events`' 2,843 B of pages a decision | measured (200,000 rows) and computed |
| Log rows, Postgres | 161 B a leaf with its indexes (heap 84.5): 694 B a decision; tiles 34.0 B a leaf (8,716 B a full tile, stored out of line): 147 B a decision | measured (500,000 rows; 2,000 tiles) |
| Answer | 352 B with a pending receipt; 2,073 B with a full one at ten million leaves | measured |
| A batch, Postgres | 3 round trips on the `unchained` pool, one signature (34 µs Ed25519; with ML-DSA-65 also 411 µs) | round trips recorded as `log.integrate` (`tests/baselines/round_trips.json`); signatures measured |
| An integrator's start | its walk from the checkpoint of the walk, at most about 65,536 leaves: at a million leaves (the checkpoint 16,960 behind) the first head in 0.25 s on Postgres and 0.27 s on SQLite, against 14.6 s and 13.4 s from leaf 0 (about 20 µs a leaf); from leaf 0 once after a rotation, or with no checkpoint it can take | measured 2026-12-10 (load 3 to 8) |
| The migration to `/5` | a read of the chain for organizations' ids past 255 bytes, in its transaction: 5.9 s a million events on Postgres (a pattern over each payload), 1.0 s on SQLite | measured 2026-12-10 (compact payloads; load 3 to 8) |
| An idle turn | one read on a reader, no transaction id | `tests/test_log_integrator.py` |

**As built, measured (0.5.0; `scripts/bench_log.py` and `scripts/bench_chain.py`, 2026-12-11).**
Each figure is measured on the shared development machine (10 cores, Postgres 16 in its own
container, SQLite 3.50.4), with the machine's one-minute load as the run began and ended; a
run that loads the machine itself (eight callers and a server) raises it. Every run began
under 3.

| Item | Measured | Load |
|---|---|---|
| Commit to signed head, Postgres, 8 callers 60 s, one server (p50 / p99) | database 0 ms away: 42 / 79 ms at a batch of 50 ms, 121 / 232 ms at 200, 541 / 1,043 ms at 1,000; 1 ms: 38 / 71, 116 / 222, 538 / 1,035; 5 ms: 45 / 82, 122 / 230, 534 / 1,035. Every decision under a head; decisions a second 184, 192, 194 (0 ms), 166, 172, 173 (1 ms), 58 at each batch (5 ms) | 1.6 rising to 7.2 |
| Decisions a second and p50, the integrator running (200 ms) in every server | `bench_chain.py --check tests/baselines/bench_chain.json`: holds, with it and without it; a decision's round trips 19, 1 under the lock, unchanged. One process, 8 callers, direct: 190 and 41.3 ms (0 ms), 174 and 45.0 ms (1 ms), 57.5 and 136 ms (5 ms), against 194 and 40.9, 178 and 44.2, 57.0 and 136 without it; two processes: 322, 215 and 70 a second, against 327, 216 and 70 | 2.7 to 5.8 (on), 2.7 to 6.0 (off) |
| A turn of the integrator, a million leaves (p50 / p99) | Postgres: 3.4 / 9.3 ms for 1 event, 7.0 / 10.7 ms for 100, 159 / 193 ms for 4,096. SQLite: 64.7 / 70.2 ms, 70.3 / 83.4 ms, 135 / 141 ms, of which its write holds the database's write lock 0.49 / 5.0 ms, 2.1 / 15.3 ms and 12.8 / 13.1 ms. Of those SQLite turns about 62 ms was its read of the tiles' sizes, which walked all of `log_leaves`' index (`MAX(leaf)` in a compound subquery is not SQLite's indexed `MAX`). Each `MAX` is now a select of its own, and SQLite's turn is 0.93 / 2.2 ms, 3.3 / 4.0 ms and 70 / 86 ms (measured again at load 4 to 5; write lock 0.16, 1.0 and 12.3 ms p50); `tests/test_log_integrator.py` holds a turn's reads to the same work at any size of the log | 2.1 to 2.2; SQLite after the fix 4 to 5 |
| A log of a million leaves made in full batches | 245 turns: 25.7 s on SQLite, 38.7 s on Postgres | 1.8 to 2.8 |
| The signer down 60 s, 8 callers on | Postgres: 23,814 events (11,907 decisions) under no head, the oldest 60.2 s old; a new integrator covers them in 1.03 s, 6 turns. SQLite: 48,214 events, 60.3 s, 0.88 s, 12 turns | 2.4 to 5.7 |
| Log rows, as built, a million leaves | SQLite: `log_leaves` 122.4 B a leaf with its four indexes (heap 48.8 at 200,000 leaves: `leaf BIGINT PRIMARY KEY` is not the rowid, so it has an index of its own, as `seq` and the two of `org`), tiles 34.3 B a leaf: 675 B a decision. Postgres: 201.3 B a leaf with its indexes (heap 93.1), tiles 35.0 B a leaf as the batches left them, 41.1 after `VACUUM FULL`: 1,018 B a decision. The design's tables above were smaller | 2.0 to 2.9 |
| Log rows at ten million leaves, Postgres (`store --bytes-only`) | `log_leaves` 2.01 GB, 201.1 B a leaf (heap 0.93 GB); tiles 344 MB as the batches left them, 34.4 B a leaf, 410 MB after `VACUUM FULL`: the same a leaf as at a million. Made in 2,442 turns, 409 s (40.9 µs a leaf) | 2.3 to 3.3 |
| `log_tiles` at one event a batch (5,000 turns of one event, from an empty log) | SQLite: 50.0 B a leaf (pages reused). Postgres: 3,886 B a leaf as left, the partial tile's replaced versions (8 KB, out of line) not yet vacuumed 25 s on; 49.1 B after `VACUUM FULL`. A site at one event a batch relies on autovacuum to reuse that space | 2.0 to 2.4 |
| Answer | a pending receipt 350 B (compact JSON); a full receipt 1,422 B at 22,116 leaves (11 hashes of proof) | |
| Export growth | 229.1 MB a million events with the organization `default` (7,834 files), in 10.6 s from SQLite and 15.4 s from Postgres | 2.2 to 2.6 |
| Verifying an export of a million events before streaming | `mendari log verify --dir`: 7.6 to 7.8 s, peak 540 to 564 MB; the TypeScript `verify-dir` (Node): 22.9 to 23.2 s, peak 1,049 to 1,069 MB (the re-check's figures, 7.7 s and 0.57 GB, 25 s and 1.07 GB, again) | 2.2 to 2.3 |
| The TypeScript `verify-dir` once it streams (2026-12-19) | 93 to 100 MiB at a million leaves and 193 to 220 MiB at ten million, against 84 MiB at ten thousand, 260 at a hundred thousand and 669 to 888 at a million for the build before it, measured beside it; 30 to 44 s of processor time at a million, against 51 to 53 | 9 to 20 |
| One receipt checked, pending receipt and answer with it | Python 0.198 ms (p99 0.213); TypeScript in Node 0.408 ms (p99 0.629); TypeScript in Chromium 153 0.2 ms (p99 0.6, the page's clock in steps of 0.1 ms); 200 runs each after 20 | 2.8 |

**Streaming verification, 2026-12-12.** We ran the 0.5.0 and streaming Python
commands in fresh processes on the same synthetic SQLite exports. These are the
medians of three alternating pairs after warmup, including startup, on an Apple
M2 Pro with Python 3.12.12 and one-minute load averages of 2.72 to 3.92. Each
export had one stream, no withdrawals, a bridge and one signed head.

| Events | 0.5.0 peak RSS | Streaming peak RSS | 0.5.0 elapsed | Streaming elapsed |
|---:|---:|---:|---:|---:|
| 10,000 | 61.5 MB | 56.9 MB | 0.30 s | 0.30 s |
| 300,000 | 206.4 MB | 57.0 MB | 2.46 s | 2.44 s |
| 1,000,000 | 532.0 MB | 59.0 MB | 7.52 s | 8.30 s |

The verifier keeps a Merkle frontier and the current bundle. It retains state per
distinct stream and recalled version, and rereads the signed heads and base tiles
to detect substitution and preserve the order of refusals. In a separate trial
with 65,537 leaves, increasing the number of streams from 1 to 65,536 raised peak
allocations from 15 kB to 7.04 MB, excluding caller inputs. Both verifiers accepted
a million-event export with 245 signed heads. The Python process used 59.2 MB in
that run. The independent TypeScript implementation still holds the tree.

**At ten million events:**

| Item | Size | How known |
|---|---|---|
| Tiles in the database | 321 MB (SQLite); 344 MB on Postgres as the batches left them, 410 MB after `VACUUM FULL` | computed (SQLite: 343 MB scaled from a million as built); measured on Postgres at ten million, 2026-12-11 |
| `log_leaves` | 1.22 GB (SQLite); 2.01 GB (Postgres), with its indexes (the design's tables: 0.77 and 1.61 GB) | SQLite scaled from a million as built (estimated); Postgres measured at ten million, 2026-12-11 |
| Tiles in the export | 321 MB | computed |
| Entry bundles in the export | 2.24 GB with the organization `default`; 2.53 GB with 36-character organization ids | computed from the leaf sizes, 2 bytes of length each |
| A site's `backups/log/` | about 2.56 GB, so a site sizes its disk for it | computed |
| `heads.jsonl` | at most one head a minute when the log grows, about 260 B each: under 0.4 MB a day, whatever the volume | estimated |

What else it costs: a mark raise on each store; a new key to keep on each; a loop that must
run; a second verifier in another language to keep in step with a specification; a CI job;
mutation testing over one more module.

**What it yields.** Today a hospital that wants to check what Mendari decided must trust the
operator's database, or verify the whole chain from inside it. With the log:

- **A hospital or an EHR holds, for each decision, a proof it can check offline**, under any
  PHI mode, that the answer it received is the one the log committed to. In the hosted service
  that is the evidence a compliance team needs to let an agent's AUTO decisions stand without
  database access to the vendor.
- **An organization in the hosted service can show its own history is complete**, without
  seeing anyone else's, and finds a fork the operator shows it once its client compares a head
  it was served with the newest head in the locked store, at least hourly.
- **An auditor checks a site from its backups folder** on another machine, with code the
  engine did not run.
- **An agent's runner can confirm**, before an irreversible effect, that the release it holds is
  in a signed head (optional; it adds the batch's latency).
- **A site pulling a community agent knows** that the archive it pulled is the one published,
  and that a recall at most 6 hours old was not hidden from it, short of a fork shown only to
  it.

What it does not change: no decision, no policy, no automation rate (the demo's evaluation
stays at 326 of 600).

## Consequences

- The integrator is a new moving part; its lag is reported and alerted, and it never gates a
  decision.
- A receipt is pending for up to a batch interval plus the integration at a site, and up to
  the scheduled job's interval in the hosted service; the number reported for E5 is commit to
  signed head, p99.
- `docs/engineering-standard.md` statement 6 gains its checks: the vectors in both verifiers,
  the tamper corpus, the export's extension check, and the client's split view.
- Every later signed format inherits the trust rule of point 4 and its rotation by tree size;
  witnesses later countersign the same notes.
- E6's replay and E7's redaction both build on `event_hash` being what a leaf binds.

## Not decided here

- **Provisioning the hosted archive.** The separate account, bucket, region and
  production role are deployment choices. The provider is AWS S3.
- **Release numbers**: the plan proposes the phases' releases; the owner approves each.

## Alternatives considered

- **A JWS head, as `release_format.py`'s.** It reuses code and is already hybrid. Rejected:
  statement 6 names C2SP's checkpoint, witnesses speak it, and a signed note is already a
  multi-signature format. The key-introduction scheme is kept, in the note's form.
- **A tree for each organization.** It hides each organization's volume from the others.
  Rejected: it gives up the one order that deployment-wide stops are checked against (point
  2).
- **A limit of one exported head a minute, as a mitigation of the volume leak.** Dropped: every
  receipt and stream leaf carries the count at each of the organization's own events, so the
  limit bounds nothing.
- **Padding each batch with filler leaves** to round the size. Rejected for now: to hide
  volume to 64 events a batch it adds up to 63 leaves a batch, up to 315 a second at 5 batches
  a second, and it does not hide the count a receipt's index gives between two of an
  organization's own events unless every batch is padded. Revisited if an organization's
  review asks.
- **Building the tree under the chain's lock**, with each decision's write. Rejected: it
  breaks ADR-0038's one statement (a node per level, or the tiles, to read and write), and
  makes every decision wait for the tree.
- **Integrating in the hosted request whose commit finds an old head.** Rejected: a read of
  `log_heads` on every decision's path, a decision that waits where the platform cannot run
  work after the answer, and racing function instances that each build and sign.
- **Heads keyed by size alone.** Rejected: a heartbeat head has the size of the one before it.
- **A head signed for every decision** (a receipt immediately in every answer). Rejected: a
  signature and a tile write on every decision's path, and a head every decision, for a
  proof the caller can have within one batch.
- **A promise signed into each answer** (a signed timestamp promising inclusion, as RFC 6962's
  SCT). Rejected: a signature on every decision's path for a promise that the pending receipt
  and a `GET` already give.
- **A link to the subject's previous event as well, and a verifiable map of every
  organization's last leaf** in the head. Proves completeness "up to this head" at the head,
  for a decision with a short walk. Deferred: it is a second authenticated structure with its
  own proofs and its own verifier code in both languages, and point 1's link with a full
  verifier at the site already proves it there.
- **The leaf as the event's fields and payload**, with no `event_hash`. Rejected: the payload
  holds what a person wrote (a hold's reason), and the leaf would make it part of every proof's
  preimage.
- **The leaf as `event_hash` alone.** Rejected: an export of leaves could not then show a
  dropped event, a backdate or an organization's stream without the database.
- **A nonce derived from a key** instead of drawn and kept. It saves 16 bytes a leaf, and
  destroying the key would make every leaf unopenable at once. Rejected: one more key in the
  environment (statement 10), and a leaf that can be opened is what an audit needs.
- **Keeping the answer's salt**, so a replay could carry it. Rejected: what is kept can be
  guessed at under `hash`; the caller keeps it, as a release token's, and may supply it.
- **Release tokens moved out of the answer's body**, so the view would be the body as served.
  Rejected: it changes a route E4 just shipped, for what a named projection gives.
- **The answer's commitment over a JCS (RFC 8785) text.** Rejected: Mendari's canonical JSON
  is Python's, already chained for every record, and JCS writes numbers otherwise (`1e-7`,
  `1`). The specification states Mendari's form, and the second verifier keeps lexemes.
- **An introduction that commits to the text of the one before it**, or to nothing. To nothing, a
  list with an introduction left out could hold (point 4). To the text before, a verifier that holds
  a later trust entry could not check the next introduction without the one that made its entry.
  Rejected for the hash of the entry, which every verifier holds.
- **Key introductions as chained events.** They would be in the chain as well, but each
  rotation would add an exclusive session and an event kind. Rejected for a leaf of the log's
  own, which the log alone needs.
- **The checkpoint key for heads too.** One key fewer to keep. Rejected: a key signs one kind of
  statement, and the checkpoint's verifiers would accept nothing new from it anyway.
- **Checking receipts in the console.** Rejected for E5 (point 9).
