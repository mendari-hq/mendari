# ADR-0037: The retry contract

## Status

Accepted, 2026-12-08, and built: phases 0 to 4 (keys and replays, the hold, release tokens,
starts and receipts, `mendari.client` and CI's retries job), each reviewed twice with one fix
round and a focused re-check, ship together in 0.4.0, with ADR-0036 and E3's ADR-0038 merged
before them. The pooler trial passed through Neon's hosted pooler (2026-12-08,
`notes/plans/e3-trials/results/e4_hosted.jsonl`) and the hosted release key is set. The deployment
evidence (the first nightly order check on the hosted service) is recorded after the release.

**CDS decision implementation, 2026-12-12.** [Hook retries](../guides/api.md#retrying-a-cds-hook)
now support both forms of key. The decision writer advances only a live, reserved parent.
A takeover of a partial hook first returns it to reserved with a new owner and generation.
The parent keeps ordered ids and scoped commitments in the existing key columns. See
`tests/test_cds_decision_replay.py` and `tests/test_cds_recovery.py`. Before relying on
derived retries, drain older writers and reconcile queued calls from versions that ignore
`hookInstance`. The unchanged store mark does not exclude those writers.

The design was proposed and revised after independent design review and a focused re-check of
that revision (2026-12-08); the text below is that design, and its "nothing here is built" and
"ADR-0036 proposed" describe the day it was written.

Written 2026-12-08 for wave E4 of the engineering program (`notes/engineering.md`, "E4. The
retry contract"; statements 2 and 3 of `docs/engineering-standard.md`). Design and test
specifications only: nothing here is built. The build plan is
`notes/plans/e4-retry-contract.md`. An independent review in four lenses (the hold, idempotency,
release tokens, and cost, marks and operations) approved the first draft with corrections. Each
finding was checked again before it was kept, and every kept finding is resolved here: "What the
design review found" lists each with what was done.

E3 is under way (ADR-0033 stage 1 merged; ADR-0036 proposed). This record adds its conditions
to the chained write as predicates on that write (ADR-0033, point 4), stated for stage 1's
two-round-trip form and for a one-round-trip form, so that either E3 outcome takes them
unchanged. Phase 2 below waits for ADR-0036 to merge (section 2, point 4).
ADR-0038 (E3's completion) sets the order with it (its point 9): phase 1 may ship first and
merges before E3's batch 4 converts `_review` and `_governance`; whichever of the two merges
second finds the simulator's seeds again; phase 2 waits for ADR-0036 and raises the marks; and
where ADR-0038's batch 2b (designed there and parked behind a trigger, its D1) moves the
decision's record to one statement, this record's one-round-trip form (section 1, point 4) is
the one that applies, with two changes ADR-0038 makes (its point 2): the zero is not read after
`COMMIT` but raised before it as `mendari.refused:stop`, so the refused try keeps nothing, as on
stage 1; and the refusal carries the typed ids the store made (the hold in force, the registry
approval as 0 or 1 for unvouched, the risk approval in force), so the rebuilt `StopsMoved` names
the hold and reads the override as stage 1 would, with no round trip added. The look-up of the
decision's own earlier commit and then `StopsMoved` follow as point 4 says.

It changes no policy. A decision changes only where it raced a stop that covered it: there it
is now capped, as the stop always meant. The demo agent's evaluation stays at 326 of 600
automated, because an evaluation sets no hold.

## Context

Every fact below was read in the code at `6a9a4e54` (2026-12-08), and checked again for this
revision.

### The hold has four windows

The simulator finds all four from committed seeds (`tests/sim/seeds.json`, `hold_faults`;
ADR-0031, section 5):

1. **`decide`.** The hold is read in `Decision.decide` (`core/decision.py`, fail point
   `decision.hold.after_read`). That read happens before the providers' answers are judged,
   and long before the record takes the chain's lock. `_Decisions.record`
   (`core/audit/_decisions.py`) prepares the record before the lock (`_prepared`): its outcome,
   its `output.held` and `action.proposed` events, its notes, its review status and its digest.
   Under the lock it reads only the head, the PHI facts and the hash epoch
   (`core/audit/_write.py`, `opening_read`). A hold committed in between is passed.
2. **`authorize`.** `Decision.authorize_action` reads `vouched()` and `automation_stopped()`
   before the store's session opens. `_Review.propose_action` then judges inside its exclusive
   session (`core/audit/_review.py`) with those earlier answers.
3. **`cache`.** `server/serving.py` keeps each hold look-up for `HOLD_SECONDS = 5.0` on an
   instance. A hold set on another instance is unseen for up to 5 s.
4. **`forgetting`.** On the instance that set the hold, the route commits first and forgets its
   kept look-ups after. A decision begun in between automates past the hold.

The same windows apply to the other two stops (section 1, point 1): a revoked registry
approval and a risk approval no longer in force are read with the hold, before the lock.

**Repeating an ask returns the old release.** `propose_action` answers an action already
proposed "as it stands now" from its chained events alone (`repeated: True`). Those events
never change for a stop. So an action released by automation is answered `released` again
after a hold that covers it. Yet `authorize_action`'s docstring calls this "the check a caller
makes right before it runs a tool".

### A request sent twice does its work twice

- No route reads an idempotency key. `server/api_docs.py` and `docs/guides/api.md` say so: "a
  decision sent again then can be a second one".
- ADR-0033, point 3 answers a decision's own cut `COMMIT` from the database
  (`_recorded_already`: a unique key's refusal, then the stored record's digest compared). That
  covers a retry inside one request only. "A caller that sends the request again is E4's".
- A hold's id is drawn inside `hold_automation` (`core/audit/_governance.py`, `ids.token_hex`),
  which the route retries for `HOLD_TRIES_S` (`server/governance_routes.py`). A try whose cut
  `COMMIT` did commit, then tried again, sets a second hold. Lifting one hold then leaves
  automation stopped.
- Some routes answer a resend with a refusal that does not say whether the first one succeeded:
  - a second review is refused;
  - publishing the same archive again is `409 versions are immutable` (`hub/registry.py`);
  - a signed site record or ticket sent again is `409 that record was sent before (its nonce is
    used)` (`hub/sites.py`, `hub/site_reports.py`).

  A caller whose answer was lost cannot tell "done" from "refused".
- Mendari's own clients do not retry a lost answer. `mendari/retrying.py` (`Retrying`, used by
  `hub/client.py` and the sandbox) says so, and waits for this wave's keys.

### The agent's service gets a new key for each call

`AgentProvider.answer_once` sends `idempotency-key: str(uuid.uuid4())` (`providers/agent.py`).

- The key's purpose is that a retry of the same request reuses it. `post_json`'s own retry on
  `429` or `529` (`retries=1`) does.
- A resent decision does not.
- `repeat` asks one case several times on purpose, expecting independent answers, so each run
  needs its own key.

### What the PHI modes really keep

- **`hash`** keeps no new text. `_prepared` keeps a held text or an action's arguments as a note
  only when `store_input == "full"` and the mode is not `hash`. `_may_keep` refuses a reviewer's
  note under `hash` (`_notes.py`), and `propose_action` keeps no arguments under `hash`.
- **But a `hash` database can still hold texts.** The mode belongs to the process, not to the
  database:
  - A database first run under `off` and later under `hash` or `encrypt` keeps its earlier notes
    as plain JSON.
  - `_note_body` reads plain JSON in any mode.
  - `_note_view` opens a note for a `reader` whenever the mode is not `off`.
  - Sealed notes from an `encrypt` period stay in the database too, unreadable without the key.

  Texts leave only by retention or erasure (`core/audit/_retention.py`).
- **A decision's answer holds more than its stored record:**
  - the held texts, as `drafts`;
  - each proposed action's arguments;
  - each answer's evidence, which can quote the input;
  - an input issue's logical resource id, where `to_record` keeps only its type.

  None of these is in the record under `hash`.

### What a stop changes

`decide` reads three things that can stop automation, and each changes different inputs of the
policy (`core/decision.py`, `core/policy.py`):

- **A hold** joins the `hold` string of `PolicyInputs`, which caps AUTO.
- **A registry approval** (an agent pulled from a registry, `_origin_holds`): without it the
  agent is not `vouched`. That joins `UNAPPROVED` to `hold` and to `blocks_to_person`, and passes
  `vouched=False` to `action_stops` and to `gate_of`, where `read` and `draft` move from the gate
  `decision` to the gate `auto`. So it changes actions released `with_decision`, not only AUTO.
- **A risk approval** (`governance_approvals`, read by `active_approval` as `revoked_at IS NULL
  AND expires_at > now`) becomes the `governance` override, which lifts the risk cap and is kept
  in the record's `governance` field. Its expiry is a time, not a row: no write marks it.
  The record names no approval: `GovernanceOverride` holds `approved_by`, `reference` and
  `allow_auto`. A `governance` override fixed in the deployment's configuration has no row at
  all.

A shadow decision joins its shadow note into `hold`, so its outcome is never AUTO; `held_from`
keeps what it would have been.

### What exists to build on

- The chain's lock, and stage 1's opening read with its literal-only rule (`_write.py`,
  `literal`).
- The look-up of a cut commit (ADR-0033, point 3).
- The fail points, and seeded ids (`core/ids.py`).
- The simulator, its planted faults (`tests/sim/planted.py`, PF-1 to PF-8) and its reference
  model's `check_hold_order` (`tests/sim/reference_model.py`).
- The writer fence, the per-row `writer` mark, and pins (ADR-0028).
- ADR-0035's rules for any new signed format.
- `mendari/retrying.py`, which imports nothing of Mendari but httpx.

### What is mutated, and through which routes

- **Documented operations.** The OpenAPI document of the widest contract deployment (registry,
  agent store and reviewers: 177 operations) lists 79 operations with POST, PUT, PATCH or
  DELETE.
- **Routes outside that deployment or outside the document:**
  - in SMART Backend Services mode: `POST /auth/token`, `POST /api/auth/clients`,
    `POST /api/auth/clients/{client_id}/keys` and `DELETE /api/auth/clients/{client_id}`;
  - `POST /api/store/pulls`;
  - undocumented: `POST /auth/logout` and `POST /api/internal/backup`.

  That makes 86 mutating routes today, found by walking `app.routes`. The standalone registry
  app (`mendari registry serve`, `create_registry_app`) is walked too: it runs without the
  engine's guard.
- **GET routes also write:**
  - sign-in: `/auth/login`, `/auth/callback`, `/smart/launch`, `/smart/callback`;
  - scheduled jobs: `/api/internal/checkpoint`, `/retention`, `/monitor`;
  - every GET that opens a decision's input for a reader chains `input.read` under the chain's
    lock (`_Decisions.get` with a `reader`, `chain_input_reads`): at least `/api/audit/{id}`,
    `/api/review`, `/api/feedback`, `/api/agents/{ns}/{name}/feedback/export`,
    `/api/store/comparisons` and `/api/store/versions/{digest}/proposed-tests`.

  A fixed list cannot be trusted to stay complete, so the test that holds the inventory finds
  writing GETs by measuring them (section 6).
- **Five of the POSTs are reads:** the four FHIR searches by POST, and
  `POST /api/system/audit/verify`.

## Decision

### 1. A stop is a line on the chain

1. **A write checks, under the lock, every stop that can change what it writes.** The stops
   are:
   - **a hold** that covers this agent and organization (a row: `automation_holds`);
   - **a registry approval revoked**, for an agent pulled from a registry (a row:
     `registry_approvals.revoked_at`);
   - **a risk approval no longer in force**, for a risk level that needs one: revoked (a row:
     `governance_approvals.revoked_at`) or expired (a time: `expires_at`).

   Holds and revocations are rows written only under the chain's lock (`hold_automation`,
   `lift_hold`, `revoke_approval` and `revoke_registry_approval` each take an exclusive
   session). So a read made after the lock is taken sees every one committed before it, and
   none can commit until the write ends. Expiry writes nothing, so the lock cannot order it.
   It is ordered by the chained time instead: the opening read returns the approval's
   `expires_at`, and Python compares it with the very timestamp the write will chain
   (`head_of`'s `created_at`, which `clock.chain_timestamp` can set later than the database's
   own time). An approval is in force for a write only if `expires_at` is after that timestamp.
   The order check (point 8) compares the same two values, so the two never disagree.

   **Where each is read.** On stage 1 the stops are facts of the opening read: scalar
   subqueries giving the first covering hold's id, the registry approval's existence, and the
   risk approval's id and `expires_at`. Each is read only where it can change the write:
   - the hold and the risk approval where the prepared write would automate: an AUTO outcome,
     an action released by automation (reason `automated`), or a shadow decision whose
     `held_from` is AUTO;
   - the registry approval, for an agent from a registry only, wherever the write releases any
     action (`automated` or `with_decision`), would automate, or is a BLOCK by the agent's own
     rule. That last case is read on purpose, not left as an exception: an agent nobody vouches
     for has its rule's BLOCK turned into HUMAN_REVIEW (`blocks_to_person`, `core/policy.py`),
     because a BLOCK is final at once and seen by nobody, which is automation in all but name.
     A revocation that raced such a BLOCK would let it stand unseen. The read costs one
     subquery on a registry agent's rule BLOCKs only; a refused input's BLOCK (no rule) is not
     turned to a person today and reads nothing.

   **Which risk approval.** The opening read takes the approval in force that expires last:
   `revoked_at IS NULL`, for this organization, agent and digest, ordered by `expires_at`
   descending. `active_approval`, which `decide` reads (`server/serving.py`,
   `approved_override`), is ordered the same way in phase 1, so the two pick the same row when
   nothing moved. The decision keeps the id of the approval it was made under, beside its
   `governance` override and outside its record. An approval in force under the lock with
   another id than that one is a moved stop: the rebuild (point 2) takes its `governance` from
   the approval found, or none.

   Every other write pays nothing. A `governance` override fixed in configuration has no row,
   so nothing is read for it, and the order check does not check it.

   **A registry's recall is not a stop under the lock.** It is read from the registry by
   `RecallWatch` in the background, not from this database, so it takes effect when that watch
   reads it, as today. The system view says so. It is named here so that no reader takes it for
   part of the line.

   The literals are the organization's id, the agent's id and its digest. `literal()` gains one
   validator for each: the organization by `core/accounts.py`'s `ORG_ID`, the agent by the
   manifest's id rule, and the digest as hex. Anything else is still a `ValueError`. The read
   still carries no request text.
2. **A write that finds a stop it was not decided under does not commit.**
   - On stage 1, the round trip that would carry the write and `COMMIT` carries `ROLLBACK`
     instead. The lock is held exactly as long as before.
   - `record` raises `StopsMoved(stops)`, which names what it found: a hold's id, a registry
     approval missing, or a risk approval revoked or expired.
   - **An earlier commit comes first.** Before anything is rebuilt, `record` asks whether this
     decision is already recorded with this very record (`_recorded_already` of the write this
     try carried: after a rebuild, the rebuilt one). A try that meets its own earlier commit (a cut `COMMIT` that committed,
     then a hold, then the retry) is answered as recorded, AUTO, and nothing is rebuilt: its
     commit came before the hold, so it was legitimate. This costs a read only on the rare
     `StopsMoved` path, and needs no fourth literal in the opening read.
   - Otherwise `Decision._record` rebuilds the decision outside the lock. The rebuild runs the
     same pure policy tail `decide` ran, with the stops as read under the lock, each by what it
     changes:
     - a hold: its reason joins `hold`;
     - a registry approval missing: `UNAPPROVED` joins `hold` and `blocks_to_person`, and
       `vouched` is False for `action_stops` and for every action's `gate_of`;
     - a risk approval no longer in force: `governance` is None, so the risk cap applies, and
       the record's `governance` field is null; another approval in force in its place: the
       override from that one;
     - then `apply(manifest)`, `_acted` for every action's disposition, and `held_from`
       recomputed for a shadow decision.

     The rebuild consistently changes everything that depends on those inputs:
     - the stored record and its digest;
     - the returned result;
     - the review status (`pending` where a person now decides);
     - the actions' dispositions and reasons;
     - the held texts: now kept as notes where the mode keeps them, chained as `output.held`,
       and handed to the caller as `drafts`, because a person now reviews them (ADR-0027).
   - The rebuild keeps the decision's id, `created_at`, answers, usage and `latency_ms`. It is
     the same decision, recorded later.
   - Then it records once more, reading the stops again. A second `StopsMoved` comes only from
     a stop committed in between: a hold or a revocation, or a risk approval replaced, which a
     rebuilt decision that still automates reads again under the new approval's id (so not
     every move lowers automation). The second rebuild is the last: a third move is answered as
     a busy store's last refusal, its usage written to the ledger and `DecisionUnrecorded` (a
     `503`) raised, and a test plants it. (Amended in phase 1's review: the first text said a
     rebuilt write reads the same stops or fewer, and made a third move an internal error.)
   - A rebuild is counted (`mendari.decision.rebuilt`, no attributes but the database's kind).
3. **A stop lifted meanwhile changes nothing.** A decision made under a stop that was lifted
   before its write is recorded as decided: capped, which only lowers automation. The order
   check never flags it.
4. **One-round-trip form (if E3 adopts it).** The same predicate travels inside the statement.
   Every row the decision writes is inserted `WHERE NOT EXISTS (covering stop)`, and a risk
   approval's expiry is compared there with the statement's own chained time. Python reads the
   main insert's row count after `COMMIT`. On zero it first looks up the decision's id, as in
   point 2, and only then raises `StopsMoved`. The tests are the same.

   **A group of decisions is pre-hashed as one chain** (`_hashed(listed, head, created_at)`):
   each member's `prev_hash` names the member before it. So no guard may skip one member's
   rows and write the next's. A group reads every member's stops in its opening read, before
   hashing; a member that finds one is taken out, rebuilt and written later, and the rest are
   hashed without it. Any guard that still sits inside a group's statement (the reservation's
   fence, section 2, point 5) guards the whole statement: if it fails for one member, the
   statement writes nothing, and the members are re-formed and hashed again.
5. **The release of an action asked for later checks the stops under the same lock.**
   `propose_action` reads the stops inside its exclusive session and passes both `vouched` and
   `automating` from that read to `ask`. The reads before the session (`vouched()` and
   `automation_stopped()` in `authorize_action`) become hints and decide nothing.

   The stops are scalar subqueries of the session's first statement, `_decision`'s `SELECT` of
   the decision's row, so the session's statements under the lock stay at 6. As E3 reduces that
   session to one write, the stops become facts of its opening read, as above.
6. **A repeated ask is judged now.** An action whose chained state is `released` is judged
   again by `disposition` with the stops as read under the lock:
   - released `automated`: `blocked`, `not_automated` while a hold, a revoked registry approval
     or a risk approval no longer in force covers it;
   - released `with_decision` by an agent from a registry whose registry approval is now
     revoked: what `disposition` gives with `vouched` False (the gate `auto`): `blocked`,
     `not_automated` for an AUTO decision, `held`, `awaiting_review` while a review is pending,
     `blocked` otherwise;
   - released by a reviewer (`confirmed`): answered as today. A person released it, and a stop
     stops automation, not a person.

   For every repeat:
   - Nothing is chained, as today, so no reason is new and no mark moves.
   - No release token is made unless the answer is `released` (section 4, point 4).
7. **The kept look-ups stay as hints.** `HOLD_SECONDS` and the generation counter
   (`serving.py`) still save a read for the policy's first judgment. Correctness no longer
   depends on them. Windows 3 and 4 close because the lock decides, not because the cache got
   shorter.
8. **One function checks the order, in the product.**
   - `check_hold_order` moves from `tests/sim/reference_model.py` to `core/audit/_order.py`,
     renamed `check_stop_order`.
   - It flags, after a covering `automation.held` and before its `automation.lifted`:
     - a `decision.created` whose record (digest-checked by `verify`) is AUTO;
     - an `action.proposed` released `automated`;
     - an `action.started` (section 5) of an action released `automated`.
   - It flags the same three after a `registry_agent.revoked` for the same organization, agent
     and digest, and also an `action.proposed` released `with_decision` by that agent and a
     `decision.created` that is a BLOCK by the agent's own rule (its record's `rule` set).
     **The window ends at a later approval.** `approve_registry_agent` can approve the same
     digest again once the earlier approval is revoked, so a revocation's window ends at the
     next `registry_agent.approved` for the same organization, agent and digest, as a hold's
     ends at its lift.
   - **Risk approvals, as far as the chain can prove.** The record names no approval (Context),
     and this record does not change `decision.created` to make it name one. So the check finds
     the approval a decision could have relied on by its organization, agent, digest, approver
     and reference, among the `governance.approved` events (whose payload holds `expires_at`).
     It flags an AUTO decision or automated release whose record names a `governance` override
     only where at least one such approval exists and every one of them was revoked
     (`governance.revoked`) before it, or had expired by its chained time. Where none matches,
     nothing is flagged: a `governance` override fixed in the deployment's configuration has no
     `governance.approved` event, and it must never be taken for a lapsed approval. Several
     matching approvals make the check conservative, never wrong. Naming the approval's id in
     the record would make it exact, at the cost of a change to `decision.created` and a mark;
     that is left to a record that needs it.
   - `audit verify` runs it. From a checkpoint, the holds and the approvals in force at the
     window's start are read from their own events, found by the indexed `decision_id`
     prefixes `hold:`, `governance:` and `registry_approval:`.
   - The simulator imports the same function.
   - The daily checkpoint job runs it in production, since the last checkpoint.
   - **An order finding is not a broken chain.** It is reported as its own class, `order`,
     beside the hash and link breaks, and never as `audit.broken`. A chain written before this
     wave can hold real races through windows 1 to 4, and an older release still writing during
     a rolling deploy can add more, since phase 1 raises no mark. So a finding on an event whose
     `writer` is before `mendari-engine/4` is listed as `legacy`, information only. From the
     first event written under `mendari-engine/4` (phases 2 to 4, which fence every older
     writer), an order finding raises an alert of its own, `audit.order`, and the system view
     shows it.

### 2. Idempotency keys

1. **The header.** Mendari follows the IETF's `Idempotency-Key` header draft
   (draft-ietf-httpapi-idempotency-key-header).
   - **The value:**
     - a Structured Field string (quoted), or, for older clients, a bare token;
     - 1 to 255 printable ASCII characters;
     - anything else is `400`, which repeats nothing it was sent.
   - **Where it appears:** it is never logged and never put in a span, a metric or an error.
     The telemetry canary (`tests/test_telemetry_canary.py`) gains it.
   - **What is stored:** only a keyed hash, `key_hash`: HMAC-SHA-256 under a key derived from
     the input hash key (HKDF, info `mendari-idempotency/1`). With no hash key (mode `off`), it
     is a SHA-256 with that label.
   - **Rotating the input hash key forgets keys.** The process keeps no previous hash key, so a
     key reserved before a rotation cannot be found after it, and a resend that crosses a
     rotation, or lands on an instance that still holds the other key during a rolling deploy,
     is a new request. A key of its own for idempotency would avoid this at the cost of one more
     secret in the environment for a rare, operator-run step. The rotation runbook says so: rotate
     with every instance at once, when keyed traffic is quiet. A test shows a rotation forgets.
2. **Scope.** A key is the caller's within one organization and one principal: the
   organization (`tenancy.current()`) and the principal's stable opaque id (`Principal.id`:
   `key:<id>`, `user:<16 hex>`, `client:<id>`, `ehr:<16 hex>`, `cds:<id>`, or `open` in open
   mode, where every caller is one principal and keys must be unguessable). Never the chain
   name, which for a person is an email. No key is read across organizations or principals, so
   no answer leaks across them.
3. **Fingerprint.** HMAC-SHA-256 under the same derived key, of the method, the route's
   template, the path parameters, the query and the body: canonical JSON where the body is
   JSON, its bytes otherwise. The headers that change what a route does are read as the query
   they stand for: each line of `X-Mendari-Shadow` as `shadow`, of `X-Mendari-After` as
   `after`, split on commas and stripped, so that a key sent with one and then without it is
   another request.
   - The same key with another fingerprint is `422` ("this key was used for another request"),
     except for a key Mendari derived itself (section 6), which is then treated as no key.
   - In mode `off` without a hash key the fingerprint is a plain SHA-256. That is no new
     exposure: such a deployment keeps the input itself, or its plain hash, in the record.
4. **The reservation is made before any work.**
   - **The tables.** `idempotency_keys` (engine) and `hub_idempotency` (registry), one shape:

     | Column | What it holds |
     |---|---|
     | `org`, `principal`, `key_hash` | the scope and the key (primary key: the three) |
     | `fingerprint` | the request's fingerprint |
     | `route` | the route |
     | `state` | `reserved`, `released`, `partial` or `committed` |
     | `generation` | an integer, raised by each takeover |
     | `claim` | a random id, new at each takeover |
     | `lease_until` | the database's time |
     | `ids` | the ids the request's effects will have, space-separated, drawn when the row is inserted and never changed (a decision's, a hold's, an action's, an evaluation's run id) |
     | `parts` | the number of the request's effects; 1 for most routes |
     | `result_kind` | what the ids name |
     | `status` | the answer's HTTP status |
     | `created_at`, `expires_at` | its times |

     A request with several effects also has one row per part in `idempotency_parts`
     (`org`, `principal`, `key_hash`, `part`; then `id`, drawn at reservation, and `state`,
     `reserved` or `committed`). No JSON document is stored, so no new pinned document.
   - **Taking it.** One unchained statement, alone in its transaction (autocommit):
     `INSERT … ON CONFLICT DO NOTHING RETURNING`. A row returned is ours. On Postgres under
     READ COMMITTED, an insert that waited on a concurrent insert of the same key gets no row,
     and a `SELECT` in the same statement does not see the row either, since its snapshot is
     older. So an empty result is followed by a fresh `SELECT` (a new statement and snapshot),
     tried again within `READ_BACK_S`; it is never taken for "no row". Its answer is then
     point 6's. A Postgres test forces the interleaving (two connections, the first holding its
     insert uncommitted), directly and through PgBouncer. `DO UPDATE … RETURNING` would return
     the row in one statement but writes a new row version on every replay; it is not taken.
   - **It is not what the request kept.** A request's answer to a busy store consults what its
     work committed (`core/db.py` `kept`): `server/errors.py` `answered` turns a `StoreBusy`
     met after any commit into `PartlyDone`, with no `Retry-After`, which no client sends again.
     The reservation's own commit would count, so a keyed decision that reserved and then met
     a busy store at its record would become a request no one may retry. So the reservation,
     a takeover and a release each run inside `repeatable()`: sent again with the same key,
     each is made again harmlessly (the resend finds the row released, point 5, and takes it
     over with its ids). A busy store after the reservation is then `503` with `Retry-After`,
     as without a key, and a test holds it (`tests/test_replay_matrix.py`). A reservation made
     inside a route's one chained write (below) is part of that write, and commits with it.
   - **On Postgres** the reservation, a takeover and a release run through ADR-0036's `counters`
     pool (each a single autocommit row; E3's completion plan names it, and phase 2's sizing
     starts from E3's connection budget), outside the chain's lock. ADR-0036 must have merged
     before phase 2, and its inventory and pool sizing count these statements and the purge. If ADR-0036 changes,
     phase 2 waits for it: reservations must not borrow readers' connections.
   - **On SQLite** there is no outside: every write takes the database's one write lock
     (`BEGIN IMMEDIATE`), which is the chain's lock there. A keyed request that does work before
     its write therefore makes two write transactions, each with its commit and WAL sync. That
     is the price of reserving before the work on SQLite. `bench_chain` measures it on SQLite,
     and the plan reports it.
   - **A route whose only work is its one chained write** (a hold, a lift, a review, an
     outcome, feedback, an erasure, an approval and its revocation, a connection set) reserves
     inside that write, in the same exclusive session. That adds no round trip, and one
     statement under the lock when a key is sent (the reservation's insert), at each such site.
     Setting a hold, which is never shed (`HOLD_TRIES_S`), is never refused for its key.
   - **Ids are drawn once per request, outside every retry.** A hold's id, an action's id and
     a decision's id are drawn when the request starts, before any try. Without a key they
     live in the request; with a key they come from the row's `ids` (or a part's `id`), so a
     takeover uses the same ones. A try inside the request that meets its own row reads it
     back, as ADR-0033, point 3 does for a decision. This alone closes the double hold, keyed
     or not, and needs no mark (phase 1).
5. **The reservation commits with the effect, and a stale claimant is fenced.**
   - **A lost guard count requires independent evidence.** PostgreSQL can confirm
     the transaction while only the unconditional usage write succeeded. When the
     answer carrying the row counts is lost, check the committed key, owner,
     generation, operation, fingerprint, result references and status. For a
     decision also require the original record digest and creation event hash.
     A superseded claimant cannot return its computed answer. A missing or
     unreadable witness cannot authorize a new call or a second usage write.
     A reservation created inside a write with lost counts resolves through
     the durable replay path, including its one-time-value omissions.
     If recording stops with an unknown outcome, leave the reservation until
     the commit can be read or its lease expires. The same rule covers JSON
     and both FHIR representations.
   - **The commit.** The chained write that carries the effect also sets
     `state = 'committed'` and its status, `WHERE` the key matches, `generation` is the
     claimant's and `state` is `reserved` or `partial`. For a part, it sets that part's row
     `committed` `WHERE` the parent's `generation` is the claimant's and the part's `state =
     'reserved'`, and the parent turns `committed` in the write of its last part.
     - On Postgres this is a sibling of the one statement, and every row of the effect is
       inserted only `WHERE EXISTS` that update. A fenced claimant's statement writes no chained
       row, and its `COMMIT` commits nothing chained. Python reads the count and answers as
       point 6 does.
     - On SQLite, `BEGIN IMMEDIATE` serializes every writer, and the update's count is read
       before the rest is written.
     - The usage rows are not fenced. They record calls that were made, so a fenced claimant's
       calls are in the ledger beside its taker's, and the ledger and the daily budget agree.
   - **Takeover.** A lease is the request's own bound under ADR-0029, plus `READ_BACK_S` and the
     client's margin. For a decision, that is its deadline, `RECORD_FIRST_S`, `READ_BACK_S` and
     `CLIENT_MARGIN_S`: 137 s at the default deadline of 120 s, 287 s at the most, 270 s. When a
     lease has passed, the next request with the key takes it over: one unchained statement,
     alone in its transaction, `UPDATE … SET generation = generation + 1, claim = …,
     lease_until = … WHERE (state = 'reserved' AND lease_until < now()) OR state IN ('partial',
     'released')`. A `released` row becomes `reserved` again; a `partial` row stays `partial`.
     So a row given back (below) or left part way is taken at once, with no lease to wait out.
     It takes no chain lock on Postgres. A claimant that was only slow (paused, cut off) then
     writes nothing at its commit. For JSON, FHIR and SMART decisions, the guard
     compares the active lease and the exact work references at commit, even if
     nobody has taken the lease over yet. A stale decision cannot start a second
     provider attempt inside the same HTTP request. A retry re-enters the request
     guard under the original key and reuses the reserved decision id.

     **Why the lease is not shorter.** A short lease renewed by a heartbeat would find a crash
     in seconds. But it takes over live claimants that merely paused, and each takeover asks the
     agent's service again: a service or a model provider that does not deduplicate then does
     the work twice. A crash is rare, so the long lease is kept, and its cost is stated: after a
     crash, a key answers `409` until its lease passes, up to 137 s at the default deadline. The
     `409`'s `Retry-After` is the lease's remaining time, at most 30 s, and the client's overall
     deadline for a route is longer than that route's longest lease (section 7).
   - **A request that ends without an effect gives its reservation back, and keeps its ids.**
     Where the answer is known to have committed nothing chained (a `4xx` from the route, a
     provider's or a quota's refusal, a `503` from a busy store before the record, a drain's
     `503`, an exception raised before the write), the agent's service may still have been
     asked, under the upstream keys made from the row's ids (section 3). Deleting the row would
     draw new ids on the resend, and so new upstream keys, and a service that deduplicates
     would do the work again. So the row is kept with its ids and its lease ended at once: one
     unchained statement, alone in its transaction and inside `repeatable()`, `UPDATE … SET
     state = 'released'`, `WHERE` the key matches, `generation` is the claimant's and `state =
     'reserved'`. A resend takes it over at once with the same ids, and so the same upstream
     keys. The row is deleted instead only where no upstream call was made (a `4xx` refused
     before any provider was asked, a quota's refusal, a drain's `503` before the work): a
     resend may then draw new ids, since nothing upstream knows the old ones. Where the outcome
     is unknown (a cut `COMMIT`), nothing is given back: the lease covers it. A release that
     fails (the store still busy) leaves the lease to run: the resend is `409` with
     `Retry-After`, which the client retries until the lease passes (section 7).
   - **A request with several effects reserves one part for each.** For example, the decisions
     of one CDS hook (up to 50 draft orders). Each part commits with its own decision. A
     request that stops part way (a busy store after some orders, answered `200` with the rest
     not decided, as today) sets the parent `partial`. The next request with the key takes a
     `partial` row over at once, with no lease to wait out, and does only the parts not
     committed, with their ids from their rows. A replay answers from all of them.
   - **What local leasing cannot promise.** One upstream execution after a crash. A claimant
     that called the agent's service and died, or was fenced, called it. The retry calls it
     again with the same upstream key (section 3), and only a service that deduplicates by that
     key executes once. The contract asks services to (`docs/guides/authoring-an-agent.md`).
     Mendari's demo service and starters do, and a test holds them to it. A model provider
     called directly is not deduplicated: the call is paid twice, recorded twice in the ledger
     (the usage rows are unfenced) and counted twice by the daily budget.
6. **What a request with a key is answered:**

   | Found | Answer |
   |---|---|
   | No row | The work, then its answer. The reservation commits with it |
   | `reserved`, lease live | `409`, with `Retry-After` the lease's remaining time, at most 30 s: another request with this key is under way |
   | `reserved`, lease past | Takeover, then the work |
   | `released` | Takeover at once, then the work, with the row's ids |
   | `partial` | Takeover at once, then the parts not committed |
   | `committed`, same fingerprint | The replay (point 7), `Idempotent-Replayed: true` |
   | `committed`, its results erased | `410`: the request's content was erased, and its answer will not be rebuilt |
   | Another fingerprint | `422` (a derived key: the work, as without a key) |
   | Neither inserted nor found after the fresh read | `503` with `Retry-After`. Never the work |
   | The store unreadable | `503` with `Retry-After`. Never the work again: a busy store is not a missing key |

   - **A replay is not spent or shed by the guard.** `server/guard.py`'s `admit` takes a model
     slot, the rate limit and the daily cap before any route. For a request with a key, the
     guard looks the key up after `auth.check` and before those: a `committed` row, or a
     `reserved` one with a live lease, is let through without a slot, a rate unit or a cap
     unit. The route then checks the fingerprint before any work, so a mismatch is `422` and
     does nothing. The look-up needs no body, which the guard does not read. It is one indexed
     read on the readers' pool, made only for a keyed request on a route the guard charges. A
     test sends a replay at the daily cap's edge and with every model slot taken, and it is
     answered.
   - **What the guard cannot see.** It reads only the header. A CDS hook's key derived from its
     `hookInstance` (section 6) lives in the body, which the guard does not read, so the guard
     charges such a replay as new work (a slot, a rate unit, a cap unit) and can shed it. An
     EHR that wants its replays uncharged sends the header. The route's own charge, one
     decision for each draft order (`server/decide_routes.py`, `charge`), comes after the
     route has found the key, and is skipped on a replay, so a replay is never charged per
     order.
   - **Lifetime.** A key lives 24 hours from its reservation, or the deployment's input
     retention if that is shorter. After that the same key is a new request, with new ids. The
     API guide says so, and says to use a fresh UUID for each logical request.
   - **Purge.** Expired rows are deleted by the retention job in batches. The index is on
     `expires_at`.
   - **Without a key,** a route behaves as today. A key is never required, because existing
     callers must keep working. The client (section 7) always sends one. The one exception is
     the CDS hook route, where the protocol's own `hookInstance` is the key (section 6).
7. **A replay is rebuilt from what the store keeps, and says what it cannot rebuild.**
   - **No answer is stored.** Storing it would keep the drafts, the arguments, the evidence and
     the secrets shown once, against the PHI mode and against erasure. So a replay builds the
     route's answer from its results, as they were first recorded:
     - a decision from its record;
     - the actions from their `action.proposed` events (as first answered, not as they stand
       now);
     - a review from its events.
   - **When something cannot be rebuilt,** the answer carries
     `replay: {"complete": false, "unavailable": {"<field>": "<why>"}}`, and every route's
     schema declares that object. The reasons:

     | Why | Meaning |
     |---|---|
     | `not_kept` | the mode, or the agent, kept nothing; or a plain note an earlier `off` period left, which a replay does not open outside `off` |
     | `sealed` | kept under `encrypt`. A replay never opens sealed material, since opening is a reader's chained read: ask for the decision as a reader |
     | `erased` | erased by a person or retention |
     | `reviewed` | a held text a reviewer has since given a verdict: a text goes to the caller only while a person awaits it (ADR-0027) |
     | `shown_once` | a secret |
     | `not_replayed` | a release token. A replay never carries one: ask for the action again, which judges the stops now and makes a fresh one |

   - **Per PHI mode,** for a decision:

     | In the first answer | `off` | `encrypt` | `hash` |
     |---|---|---|---|
     | Outcome, answers, reasons, priority, usage, governance, workflow run | rebuilt | rebuilt | rebuilt |
     | Evidence | rebuilt where the record kept it (`store_input: full`) | `sealed` | `not_kept` |
     | Input issues' resource ids | type only, `not_kept` (never kept, `to_record`) | same | same |
     | Drafts (held texts), while the review is pending | from the plain note where kept; `erased` | `sealed`; `not_kept` for a plain note an `off` period left | `not_kept`, even where an earlier `off` period left notes |
     | Drafts, once the review is resolved | `reviewed` | `reviewed` | `reviewed` |
     | Action arguments | as drafts while pending; `not_kept` after | `sealed` | `not_kept` |
     | Release token | `not_replayed` | same | same |

   - **Secrets shown once are never shown again.** These are an API key, a rotated key, an
     invitation link and a registry token. Their replay is the object's id and metadata, with
     `secret: shown_once`, and the guide says to revoke and make another.
   - **The answer to an erasure.** Erasure writes nothing to the key tables: a search of them
     inside the chained erasure would scan unindexed ids under the chain's lock. Instead a
     replay reads the record it rebuilds from, and answers `410` where the record shows the
     input erased. The fingerprint needs no clearing: it is an HMAC, or under `off` without a
     hash key the plain hash the record keeps anyway, and it expires with the row.

### 3. The key sent to the agent's service

- **The key's form.** It derives from the decision, not from a new UUID:
  `mendari-up1-` + base64url(SHA-256(`mendari-upstream-key/1`, then the length-prefixed fields:
  scope, slot, purpose, run, draw)), cut to 43 characters.
  - A decision uses its id as its **scope**. A stored evaluation job uses
    `eval:<job id>:<case>`. Keyed evaluations and version tests use
    `eval:<run id>:<case>`. The case index starts at zero. Version tests number
    the agent's own cases first, then probe cases and accepted corrections in
    dataset-id order and file order within each dataset. An input in two datasets
    has two distinct positions. A synchronous run cut short
    starts over from case zero with the same scopes. The command `mendari eval` and
    an unkeyed HTTP run use each case's own decision id. A connection check uses
    `check:<id>` with a fresh id per check.
  - **slot:** the provider's.
  - **purpose:** `answer`, or `check` for a second signal.
  - **run:** the repeat's index, from 0.
  - **draw:** a counter for any further ask of the same slot, purpose and run within one
    scope, from 0.
- **Why no secret.** The key is not a secret, only deterministic and opaque.
- **Repeat stays diverse.** Each run of `repeat` and each draw has its own key, so independent
  answers stay independent.
- **The same call keeps its key.** `post_json`'s retry of one call, a retry of the decision's
  record, and a takeover all send the same keys, because a decision's id (and an evaluation's
  run id) is drawn once, before its providers are asked (section 2, point 4):
  - from the row's `ids`, or the part's `id`, when the request has a key;
  - at the request's start, when it does not.

  A test holds that a takeover sends byte-identical upstream keys.
- **A resend without a key** is a new decision with new upstream keys: honest, as today.
- **A key reused after its 24 hours** is a new request with new ids (section 2, point 6), so
  its decision cannot collide with the old one's.
- **The simulator's seeds move.** Drawing the ids earlier changes the seeded draw order. The
  committed runs are recorded again (`replay`) in phase 1, and the four hold seeds are turned
  to find nothing (ADR-0031). If phase 2's reservation moves the draw order again, they are
  recorded again there.

### 4. A release is a signed statement, with a stated lifetime

1. **Format `mendari.release/1`.** A JWS in the JSON General Serialization (RFC 7515,
   section 7.2.1).
   - **Why that serialization.** It is the only JWS form that carries several signatures over
     one payload, so ADR-0035's hybrid is born into it with no new version.
   - **The payload** is canonical JSON (sorted keys, no spaces), base64url:
     - `fmt` and `iss` (the deployment);
     - `aud`: the principal the token is for, by its stable opaque id (`Principal.id`, for
       example `key:<id>`), never its chain name, which for a person is an email. It is the
       caller of the answer that carries the token. A runner that is not that caller asks for
       the action itself (a repeated ask, point 4), and gets a token addressed to it;
     - `org`, `sub` (the action's id), `dec` (the decision's id), `act` (the action's declared
       name) and `eff` (its effect);
     - `args`: base64url(SHA-256 over the length-prefixed fields `mendari-release-args/1`,
       `salt`, the canonical name, and the canonical JSON of the arguments), with the random
       16-byte `salt` in the token. The runner holds the arguments and checks them. Mendari
       keeps neither the salt nor the token, so the chain gains nothing to guess at, and a
       token is never made again from storage (point 4).
     - `rel`: the releasing event's `seq` and `hash`. This is the governance revision that
       allowed it: the chain's position, before which no stop covered it.
     - `gov`: the approval in force, if any.
     - `chk`: `offline` or `online` (point 3).
     - `iat`, `exp`, `jti`.
   - **Each signature's protected header:** `alg`, `kid` and `typ` (`mendari-release+jws`).
2. **ADR-0035 from birth.**
   - **Key ids name their algorithm:** `ed25519:<16 hex>`, and later `mldsa65:…`.
   - **Algorithms.** Today's signature is `Ed25519`, the fully specified name of RFC 9864, not
     the polymorphic `EdDSA` of RFC 8037 that RFC 9864 deprecates. ML-DSA-65 is added beside it
     under the name IANA registers for JOSE (`ML-DSA-65`), signed with the empty FIPS 204
     context, as the JOSE and COSE specification for ML-DSA fixes for that name. This is a
     deliberate exception to ADR-0035, point 2, for formats wrapped in JOSE: a standard verifier
     must be able to check the token, and the domain is already separated by the signed
     protected header's `typ` and the payload's `fmt`. Both names and the context rule are
     checked against the then-current RFC and draft when the ML-DSA signature is built.
   - **What a verifier requires comes from the trusted key set,** never from the token. The
     issuer's entry lists one key per algorithm (two at most), and every key in the entry must
     sign. A signature under a `kid` the entry does not hold is refused, not ignored. There is
     no downgrade, as ADR-0035's point 3 says.
   - **Caps:**

     | Item | Cap |
     |---|---|
     | Signatures | 2 (the trust entry's size) |
     | Each signature | 4,500 base64url characters (ML-DSA-65's 3,309 bytes are 4,412) |
     | Protected header | 512 bytes (683 characters in base64url) |
     | Payload | 2,048 bytes (2,731 characters in base64url) |
     | An introduction's payload | 4,096 bytes (5,462 characters): it names a whole key, and ML-DSA-65's is 2,603 characters |
     | Token | 16 KiB, above the sum of its parts at their caps (about 13 KiB with the JSON around them; an introduction at its caps, about 15.9 KiB) |

     Measured: 924 bytes with one Ed25519 signature, and about 5.4 KiB once ML-DSA-65's
     signature joins it.
   - **The library** is pyca/cryptography. No JOSE dependency, and Mendari writes no
     cryptography of its own.
   - **One verifier.** The format, the caps and the verifier live in one module,
     `mendari/release_format.py`, which imports nothing of Mendari and only pyca/cryptography.
     `core/releases.py` signs with it, and the client (section 7) verifies with it, so the two
     cannot drift. An import contract holds that it stands alone.
3. **Lifetime and the only window.** A token lives `MENDARI_RELEASE_TTL_S` seconds: 60 by
   default, settable from 10 to 60, never above. A verifier allows 5 s of skew. So the stated
   window is the lifetime plus 5 s:
   - A token is made only from an answer `released` whose stops were read after its chained
     release. Its `iat` is therefore never before a stop committed before it.
   - After a hold, a token already in a runner's hands is good for at most 65 s, measured on
     the deployment's clock.
   - **The runner's clock.** `exp` is checked where the runner is, on its clock. The client
     (section 7) does not trust that clock alone: it judges a token's age as the time elapsed
     on its own monotonic clock since the answer arrived, capped at `exp − iat`, and refuses the
     token if either that or its wall clock says it has expired. A runner that does not use the
     client must keep its clock within the 5 s skew of the deployment's (NTP). The guide and the
     threat model state this assumption, and a test runs the client with a skewed clock. An
     effect checked online (below) does not depend on any runner's clock.
   - Why 60 s: a runner asks right before it runs (section 1, point 6), and a hold must bite
     within a minute.

   **An effect that cannot be undone is checked online.** `core/policy.py` gains
   `ONLINE_EFFECTS = {CONTACT, ORDER}` (sent to someone, or placed), pinned by
   `tests/test_gate_constants.py`, and two functions that use it, which mutation measures:
   `check_of(effect)`, `online` or `offline`, and `start_required(check)`. Everything that
   turns an effect into `chk`, or decides whether a start is required, calls only these. The
   gate code only tightens.
   - An online action's answer says `check: online`, with or without a token, and so does its
     token's `chk`.
   - A runner must start it with Mendari before acting (section 5). The start checks the stops
     under the lock and is taken once per action.
   - `write` (correctable), `read` and `draft` are offline within the window: no start, no
     call back.
   - A manifest cannot loosen this (spec unchanged).
4. **When a token is made.**
   - An answer that releases an action makes one, addressed to its caller: the first answer,
     and every repeated ask that is still `released` (section 1, point 6). For the first, `iat`
     is the releasing event's chained time; for a repeat, the time the stops were read under the
     lock. `jti` is the action's id with that `iat`.
   - A replay never carries a token (`not_replayed`, section 2, point 7). The salt is random and
     kept nowhere, the arguments are not kept under `hash`, and a replay never opens sealed
     material, so no token could be made again. A runner whose answer was lost asks for the
     action again, which re-judges the stops and gives a fresh token.
   - No token is ever made while a stop covers the action.
   - Tokens are not chained, because `rel` ties each to the chain. So `action.proposed` keeps
     its payload.
5. **Keys.**
   - `MENDARI_RELEASE_KEY` is a 32-byte Ed25519 seed in base64, as `MENDARI_CHECKPOINT_KEY` is
     (`core/checkpoint.py`).
   - The keys are published at `GET /.well-known/mendari-release-keys` as
     `mendari.release-keys/1`: for each issuer, its current entry (one JWK per algorithm), its
     next key if one is announced, and its previous keys, each with the **introduction** that
     brought it in. An introduction is a statement, signed by the key before it, that names the
     key after it, as ADR-0035, point 3 introduces an ML-DSA key beside a pinned Ed25519 key.
     The same mechanism later carries that ML-DSA key. The set is cacheable for 60 s.
   - **Rotation, in three steps.**
     1. `mendari release-key rotate` makes a new seed and prints it with an introduction of its
        public key, signed by the current key. The operator sets `MENDARI_RELEASE_NEXT_KEY`
        (the new public key and its introduction) on every instance. Every instance then
        publishes the next key; none signs with it.
     2. After at least the token lifetime, the skew and the set's cache (125 s; the runbook
        says 10 minutes, for a rolling deploy), the operator moves the new seed into
        `MENDARI_RELEASE_KEY` and the old public key, with the introduction, into
        `MENDARI_RELEASE_PREVIOUS_KEYS`.
     3. Previous keys stay published for 30 days, so a client that polls rarely can follow the
        chain of introductions. A client away longer is pinned again by hand.
   - **Tokens off.** Unset, no token is made. The system view says `release tokens: off`
     (attention), and an action's answer still says `check: online` or `offline`. An online
     action is still started with Mendari, by its action id (section 5), so a hold still bites
     before an irreversible effect. The site's installer generates the key, as it does the
     others, and the hosted service's operator sets it.
   - This adds a key to the environment, beside the checkpoint's. Statement 10 (E7) moves both
     into a key manager. This record does not pretend otherwise.

### 5. An effect has a receipt, and what has none is listed

Start and receipt are for online effects only. An offline action has neither: it runs within
the token's window with no call back, and the runner's own system deduplicates it by the
action's id, which the client passes as `effect_key`. That keeps every reversible action off the
chain's lock after its release, which is why "every effect online" is rejected (Alternatives).

- **Starting an effect: `POST /api/actions/{action_id}/start`,** for an action whose check is
  `online`. Its body is `{"token"}` when tokens are on (the token names the decision, `dec`),
  and `{"decision_id"}` when they are off: the action's id in the path, and the id of the
  decision it is of. (Amended as built: there is no index from an action's id to its decision,
  whose row the start reads with the stops, so the caller names it; with a token, a
  `decision_id` sent beside it must be the token's.) An offline action's start is `409`,
  `offline` (a start is never required for it).
  - **Who may.** The permission `decide` (scope `DECIDE`), as for asking for the action; a
    caller of the action's organization; and, with tokens on, the principal the token is for:
    the caller's `Principal.id` must equal its `aud`. Anything else is `403`.
  - It is one exclusive session. Its opening reads the action's chained state with the stops
    as scalar subqueries (section 1), then it chains in one write sent with its `COMMIT`
    (ADR-0038). A start of an action released by
    automation is refused (`409`, `not_automated`) while a stop covers it, and (`409`,
    `agent_changed`) where another version of the agent serves than the one that decided, as an
    ask is; a person's release stands.
  - It chains `action.started` (`action_id`, `start_id`, `runner`: the caller's
    `Principal.id`, `requested_by`: its chain name, bound to its organization). At most one
    start is taken for each action: a second is `409` naming the first start, whatever the
    stops say by then.
- **Reporting it: `POST /api/actions/{action_id}/receipt`.**
  - The body is `{"decision_id", "start_id", "outcome": "done" | "failed" | "unknown"}` (the
    decision named for the reason the start's is). It chains `action.effected`. There is no free text and no external reference: an order number can
    name a patient.
  - **Who may.** The start's runner (the same `Principal.id`), with the permission `decide`;
    and, for `unknown` only, an administrator of the action's organization, for a start whose
    runner never reported.
  - The same receipt again replays. After a runner's `done` or `failed`, another outcome is
    `409`. After an administrator's `unknown`, the runner's `done` or `failed` is still taken,
    as a second `action.effected`: the truth replaces the guess, never the reverse.
- **The state is shown.** An online action's state reads `released`, `started` (unresolved),
  `done`, `failed` or `unknown`. The system view lists starts older than an hour with no
  receipt, and online actions released more than an hour ago with no start (a release chained
  before `mendari-engine/4`, when nothing asked for a start, is never listed). A release never
  started takes no receipt: it stays listed until it leaves the events the list reads.
- **What it costs.** Two exclusive sessions for each online action, so two new sites in the lock
  ratchet and two scenarios in `tests/baselines/round_trips.json`, recorded when built and
  explained in the pull request. Offline actions add nothing.
- **What has no receipt is listed.**
  - `docs/security/effects.md` lists each effect Mendari's own code has upstream, and what
    records it:
    - a call to an agent's service or a model: the usage ledger;
    - a post to the alert webhook: `alert_deliveries`, which receivers deduplicate by its
      `Mendari-Delivery` id (HMAC-signed as today, a symmetric signature ADR-0035 leaves alone);
    - a FHIR read: none, since it is a read;
    - a registry pull, and RecallWatch's reads of the registry: the store's version;
    - an offline action: none by design; the runner's own system, by `effect_key`.
  - **The list is held to the code's outbound calls, not to the fail points.** The fail points
    do not cover every outbound call: `hub/client.py` and `server/recalls.py` have none today.
    A test walks the package's syntax trees for every construction of an httpx client or
    request (`Client`, `AsyncClient`, `request`, `get`, `post`, `stream`) and every `urlopen`,
    and requires each module to be listed in `effects.md` or excluded with its reason
    (`mendari/client/`, `agent_kit`, `sandbox/`, `install.py`, `evals/probe_model.py`, each named
    with why). Today that finds `alerts.py`, `hub/client.py`, `install.py`,
    `providers/agent.py`, `http.py`, `judge.py`, `llm.py` and `reach.py`, `sandbox/*`,
    `server/recalls.py`, `standards/fhir_client.py` and `evals/probe_model.py`. A new outbound
    call fails it until it is listed. `hub/client.py` and `server/recalls.py` gain fail points
    (`upstream.registry.*`), so the simulator can cut them too.
  - A runner's online action whose runner never reports has no receipt. It is listed by the
    system view, never invented.
- **These are not E5's receipts.** An effect receipt is a chained event like any other. E5's
  inclusion receipts (a Merkle proof that an event is in a signed head) will prove these events
  as they prove a decision. E4 adds no tree, head or proof.

### 6. Every mutating route takes a key or is named with a reason

- **The rule is one table in the code,** `server/idempotency.py` `ROUTES`, which maps each
  `(method, route)` to its policy (keyed, keyed with a natural key, or excluded) and its
  reason.
- **The test that holds it,** `tests/test_idempotency_routes.py`, walks `app.routes` in every
  deployment the contract test builds, in SMART Backend Services mode, and in the standalone
  registry app. It fails on:
  - a POST, PUT, PATCH or DELETE that is not listed;
  - a listed route that is not there;
  - **a GET that writes and is not listed.** This is measured, not listed by hand: the test
    calls every GET in the contract world, with a reader where the route takes one, and fails
    if the chain or any table grew and the route is not in `ROUTES`.
- **Each keyed route is sent twice,** with the answer dropped before its commit and again after
  it. It must give one set of chained events, one distinct upstream key for each slot, run and
  draw, and one answer, which the replay matches on every field it carries.
- **Each excluded route sent twice** must chain nothing beyond what its reason says.

| Routes | Policy | What a replay carries, or why excluded |
|---|---|---|
| `POST /api/agents/{ns}/{name}/decide`, `…/fhir/decide`, `POST /fhir/$decide`, `POST /api/smart/decide` | keyed; one part a decision | Section 2, point 7 |
| `POST /cds-services/{id}` | keyed; when no header comes, the key is derived from the request's `hookInstance` (CDS Hooks: unique for each hook call), scoped to the CDS client. A derived key's fingerprint covers only the stable parts: the hook, `hookInstance`, `context` and the draft orders' ids, never `fhirAuthorization` or `prefetch`, which an EHR refreshes on a retry. A derived key whose fingerprint differs is treated as no key: the call is decided anew, as today. One part for each decision | As a decision, for each |
| `POST /api/agents/{ns}/{name}/actions` | keyed, beside today's natural repeat (same name and arguments) | The first answer's action id, disposition and check; never a token (`not_replayed`) |
| `POST /api/actions/{id}/start`, `…/receipt` (new) | keyed; natural: one start for each action; for each start, one receipt, and the same receipt again replays, except that a runner's `done` or `failed` is still taken after an administrator's `unknown` (section 5) | The start's or receipt's id |
| `POST /api/review/{id}`, `POST /api/audit/{id}/outcome`, `…/feedback`, `…/erase`, `POST /api/written/labelling/{id}` | keyed; reserved in their one write | The resolution as chained; a note as drafts are |
| `POST /cds-services/{id}/feedback` | natural, for each item: one body carries 1 to 50 items, so each is deduplicated by its card's id, outcome and `outcomeTimestamp` inside `record_card_feedback`. A header, if sent, is honoured too | As recorded |
| `POST /api/holds`, `DELETE /api/holds/{id}` | keyed, reserved in the one write; id drawn once per request | The hold as set; the lift as done (today a second lift is `404`) |
| `POST`/`DELETE /api/governance…`, `/api/registry-approvals…`, `POST /api/notice/acknowledge` | keyed, in the one write | As recorded |
| `PUT`/`DELETE /api/connections/{ns}/{name}` | keyed | The original connection revision or the original empty deletion acknowledgement |
| `POST /api/connections/{ns}/{name}/check` | excluded | Each probe intentionally contacts the service again. Its response is transient. |
| `POST /api/agents/{ns}/{name}/evals` | The reservation draws a run id and binds the resolved inputs before provider work. The lease covers the whole run. | The original report and comparison, with figures from that report |
| `POST /api/store/versions/{digest}/tests` | Bind the ordered run and reader mode before any call. Audit attempted corrections and check the common source head under the publication lock. | [Aggregate receipt](../guides/api.md#retrying-a-versions-tests), with case arrays `not_kept`. Proposed counts require original and current input permission. |
| `POST /api/store/…` (agents' improvement, copies, datasets, jobs, a job's `advance`, keys, promotions, a promotion's `retire`, uploads, an upload's `complete`, versions, a version's `edits`, proposed tests, pulls); `DELETE /api/store/keys/{id}`, `…/versions/{digest}` | keyed (`advance` today runs a second slice when sent twice) | The object as recorded |
| `PUT /api/store/uploads/{id}/parts/{n}` | keyed; natural: the same bytes for the same part are answered as the first | As recorded |
| `POST /api/auth/access-requests`, `…/{id}`, `POST`/`DELETE /api/auth/invitations…`, `…/accept`, `POST /api/auth/keys`, `…/rotate`, `DELETE /api/auth/keys/{id}`, `DELETE /api/auth/members/{id}`, `PUT …/roles`, `POST /api/auth/clients`, `…/keys`, `DELETE /api/auth/clients/{id}` | keyed | As recorded; an invitation's link and a key's secret `shown_once` |
| `POST /api/registry/…` (namespaces, their keys, reviews of agents, namespaces, publisher types and sites, a version's recall and deletion, sites and their keys, tokens); `DELETE` of a site key or token | keyed (`hub_idempotency`) | As recorded; a token `shown_once` |
| `PUT /registry/v1/agents/{ns}/{name}/{version}` | natural: the same archive (digest) is answered as the first, not `409 immutable`; another archive is still `409`. The header is honoured too | As published |
| `POST /registry/v1/…/evaluations`, `…/reports`, `…/yank`, `POST /registry/v1/tickets`, `…/withdraw`, `POST /registry/v1/namespaces/{ns}/keys` | natural: a signed record carries its own key, its nonce or its id. The same signed bytes again are answered as the first; the same nonce with other bytes stays `409` (today any resend is `409 nonce used`) | As recorded |
| `POST /api/internal/backup`; `GET /api/internal/checkpoint`, `…/retention`, `…/monitor` | natural, by their own design: a checkpoint for each date, retention that purges nothing more, the monitor's day claims (ADR-0028, point 7). A test sends each twice | Excluded from the header |
| `POST /fhir/AuditEvent/_search`, `…/CodeSystem/_search`, `…/Provenance/_search`, `…/Task/_search`; `POST /api/system/audit/verify`; every GET that chains `input.read` (Context) | excluded: reads. An `input.read` a read chains is a true record of a second read | |
| `POST /api/system/alerts/test` | excluded: a test post that records nothing; again is a second test, its purpose | |
| `POST /api/system/ehr-check` | excluded if the build finds it only reads the EHR; keyed otherwise | |
| `POST /api/auth/organization`, `POST /auth/logout`, `POST /api/smart/logout` | excluded: they set or end the caller's own session; again sets the same or ends nothing. The build verifies that none chains an event | |
| `POST /auth/token` | excluded: OAuth's token endpoint (RFC 6749) makes a new five-minute token each call. A lost one expires; asking again is the protocol's retry | |
| `GET /auth/login`, `/auth/callback`, `/smart/launch`, `/smart/callback` | excluded: a browser's redirects. A sign-in's state is single-use by design, so a repeated callback is refused and the person signs in again; nothing is chained twice | |

The CDS route's derived key changes one thing for a caller that sends no header: two hook
calls with the same `hookInstance` and the same stable parts, at the same time, are now one
decision, and the second waits (`409`) for the first instead of making another. That is the
point of `hookInstance`; the changelog says so. Such a replay is still charged by the guard,
which reads no body, and can be shed like new work; the route's per-order charge is skipped
(section 2, point 6). The CDS feedback route's per-item natural key
records a resent item once instead of twice, and the changelog says that too.

**Connection revisions.** The connection id is stable even through a clear.
The result names the exact `agent_connection.set` event by subject,
predecessor and hash. The remaining fields are three UTC times (or a dash
when absent) and two flags saying whether the setter is also the token setter
or the origin grantor. The key row retains no endpoint, credential or actor
text. When an omitted token leaves the connection unchanged, commit only
the key and locate the preceding set under the same lock.

The caller must still be allowed to administer the agent. A request to allow
an origin still needs the current operator role. A replay never calls the
service or resolves its host. Return the original endpoint only while its
exact revision is current and the submitted address agrees. After replacement
or clearing, report the old endpoint and any unprovable actor as `not_kept`.
Never show the replacement address in the old reply. A new token, removing
the token and omitting it are distinct requests.

### 7. One Python client

- **Where it lives.** `mendari.client`, in the package, with no new dependency (httpx and
  cryptography are already ones).
- **What it may import.** Only `mendari.retrying` and `mendari.release_format`, which import
  nothing of Mendari themselves. `mendari.client`, `mendari.release_format` and
  `mendari.retrying` join the stand-alone contract that `errors`, `parallel` and `agent_kit`
  already keep (`pyproject.toml`), which forbids every other part of Mendari, not only
  `core` and `server`.
- **One retry policy.** The client's transport is `mendari.retrying.Retrying`, extended with
  keys: a request that carries a key may be asked again after a lost answer, which `retrying.py`
  today refuses until this wave. Its docstring changes to say so. Mendari's own clients
  (`hub/client.py`, the sandbox) send keys through it in phase 4, so their lost answers are
  retried too.
- **The key.** Every mutating call carries a key: a UUID made for each logical call, or the
  caller's. The client keeps it across every retry.
- **What it retries,** and only these:
  - a connection error or timeout, for a call that carries a key;
  - `503` and `429` with `Retry-After`;
  - `409` with a key in progress, after its `Retry-After`.

  It retries with jittered exponential backoff inside an overall deadline. It never retries any
  other `4xx`. **The overall deadline is longer than the route's longest lease** (section 2,
  point 5): 300 s by default for a decision, above the 287 s lease at the longest deadline,
  so a crashed claimant's key is taken over before the client gives up.

  **A keyed call is bounded by that deadline, not by `TRIES`.** `Retrying` today stops after
  `TRIES` (3) sends and waits out only a `503`'s `Retry-After`. For a call that carries a key
  it keeps asking, `503`, `429` and a `409` for a key in progress alike, each after its
  `Retry-After`, until the deadline; three tries of 30 s could never outlast a lease. A call
  without a key keeps `TRIES`, as today.
- **What it exposes.** `replayed` and `replay.unavailable`, as data, never as an error.
- **Releases.** It verifies release tokens with `mendari.release_format` against the issuer's
  published set, pinned on first use (ADR-0035's trust rule):
  - a key it does not know is accepted only through introductions from a key it pins
    (section 4, point 5); on an unknown `kid` it fetches the set again, at most once a minute;
  - a token's age is judged on its own monotonic clock as well as on its wall clock (section 4,
    point 3);
  - once it has seen tokens from an issuer, it refuses a `released` answer without one, so a
    token stripped on the way is not a silent downgrade;
  - a replay whose `replay.unavailable` names the token `not_replayed` is not such a
    downgrade: a replay never carries one (section 2, point 7). The client asks for the action
    again with a fresh key. That ask is today's natural repeat (the same name and arguments),
    which judges the stops now and, if still `released`, gives a fresh token (section 1,
    point 6).
- **Recovering a release.** The action runner requires a current judgment
  even when release signing is disabled. Both the replay header and the
  replay metadata identify historical answers. If the server keeps returning
  historical releases, the runner may make up to five new asks within the
  initial retry deadline. Exhaustion prevents the effect, including on the
  first use of a client. An explicit key can still recover an unsigned
  judgment for inspection.
- **Running an action.** `run_action(decision, action, effect)` does the whole sequence:
  1. authorize (a keyed ask, which judges the stops now);
  2. check the token, where tokens are on;
  3. for an action whose check is `online`, `start`; it never runs an online action without a
     start taken, and stops if the start is refused;
  4. call `effect(effect_key=action_id)`, so the runner's own system can deduplicate;
  5. for an online action, send the `receipt`. A crash before it leaves a start that the system
     view shows as unresolved.

  An offline action takes neither `start` nor `receipt`. The client calls only the runner's
  own `effect`, in the runner's process; Mendari's server still runs no effect (ADR-0023). The
  wording of ADR-0023 and the project's rule ("Mendari authorizes an action and records it,
  and runs none") gains that sentence when the client is built (phase 4).
- **Tested against the contract** (`tests/test_client_contract.py`): every keyed operation of
  the OpenAPI document, through a transport that drops answers, with tokens on and off.

## The permanent scenario, written first

`tests/test_retry_contract.py`, on SQLite and Postgres and under each PHI mode (`off`,
`encrypt`, `hash`). It runs on the simulator's scheduler (`tests/sim/`), from committed seeds.
It has two parts, so that each phase has a part that must pass:

- **`test_the_hold_line_through_two_instances`** (phase 1, no keys): two served instances of the
  demo agent; decisions that propose `assign_queue`; a hold set during the run on the other
  instance; commits cut by `db.commit.before`, `db.commit.sent` and `db.commit.after`. It ends
  with `check_stop_order` passing, every decision after the hold capped with its texts held,
  and a decision whose own commit came before the hold answered as recorded, not rebuilt.
- **`test_one_assignment_through_two_instances`** (the whole contract), marked
  `xfail(strict=True)` with the reason "E4 phases 2 to 4" until those merge, so it must flip
  when they do:
  1. Two served instances of the demo agent.
  2. A decision that proposes `assign_queue` (a `write`, offline) and
     `send_acknowledgement` (a `contact`, online), with a held draft in a variant where the
     outcome is HUMAN_REVIEW.
  3. The same keyed request sent to both instances, with:
     - the answer dropped around both commits (fail points `db.commit.before`,
       `db.commit.sent`, `db.commit.after`);
     - retries at once;
     - a hold set during the run on the other instance;
     - the first instance killed (`crash`) between the reservation and the commit.
  4. The client's `run_action` for both actions, retried the same way.

  It ends with all of the following.

  - **One decision.** Its record, its chain events, and one committed key row.
  - **One upstream key for each slot and run,** the same across the takeover.
  - **At most one assignment** (the runner's effect counter, by `effect_key`), with no start
    and no receipt; **at most one acknowledgement,** with one start and either a receipt or
    the start shown as unresolved.
  - **The governance revision that allowed it,** or the hold that capped it:
    - each token's `rel` matches the releasing event;
    - `check_stop_order` passes the chain, starts included;
    - if the hold came first, the decision is HUMAN_REVIEW with its texts held, and no token
      was made.
  - **Replays that agree** with the first answer on every field they carry. Each field they do
    not carry is named by the replay matrix for that mode.

## Migration and marks

What changes, as ADR-0028, point 6 pins it. This was checked against `tests/pins/`, not assumed.

- **The engine: `mendari-engine/3` to `/4`.**
  - Two new tables, `idempotency_keys` and `idempotency_parts`, with their indexes.
  - Two new chained kinds, `action.started` and `action.effected`, with their payload keys,
    listed in `standards/audit_fhir.py`'s code systems. `tests/test_chain_orgs.py` holds that
    list equal to `DECISION_KINDS`, so `audit verify` checks that each is bound to its
    organization.
  - A new vocabulary: an effect's `outcome`.
  - No change to `decision.created`, `action.proposed`, `output.held` or any document.
- **The registry: `mendari-registry/2` to `/3`.** New tables, `hub_idempotency` and its parts.
  No new event kind: natural keys read what is already stored.
- **One migration for each store, in one release.** Phase 1 below is mark-neutral and may ship
  first, alone or in a release of its own. Phases 2 to 4 ship together, so each mark rises once.
- **Every release before the one that raises the mark is fenced** after the migration. Going
  back is a restore (ADR-0028). The older-releases job (`tests/support/older.py`, which lists
  releases up to 0.3.2 today) gains every release published before phase 2: 0.3.3, and a
  phase-1 release if one is made.
- **Not raised by phase 1.** The stops' read is a read. A rebuild writes rows of existing kinds
  and keys, and its reasons are today's. Drawing ids once changes when they are drawn, not what
  is written. A repeat's new answers chain nothing. Order findings are reported, not written.
  The pin test proves it, and phase 1's checklist requires that proof.

## What it costs, and what it yields

- **Yield:**
  - A runner, a queue with at-least-once delivery, or an EHR integration may resend blindly and
    get one effect.
  - A stop (a hold, a revoked registry approval, a risk approval no longer in force) takes
    effect exactly at a point on the chain, with no seconds of grace on any instance.
  - A reversible automated action (the demo's `assign_queue`) runs within a minute of its
    release with no call back.
  - An action that cannot be undone runs once, checked at the moment it starts, with tokens on
    or off.

  This is what lets an operator leave automation running unattended with retries on.
- **Round trips and the lock:**
  - `_Decisions.record`: no statement added under the lock. The stops are subqueries of the
    opening read, read only where they can change the write; the commit's update is a sibling
    of the one statement.
  - `propose_action`: no statement added. The stops are subqueries of `_decision`'s `SELECT`;
    its ratchet site stays at 6.
  - A keyed request that does work before its write: one more round trip, the reservation. On
    Postgres it is outside the lock, through ADR-0036's `counters` pool. On SQLite it is a second write
    transaction under the database's one write lock, with its own commit, measured by
    `bench_chain` on SQLite.
  - A keyed request on a route the guard charges (model work, a capped route): one more indexed
    read, on the readers' pool, before the slot and the limits.
  - A keyed request known to have committed nothing: one more unchained statement, the release
    (or, where nothing upstream was asked, the delete).
  - A keyed route with one write: no round trip, and one statement more under the lock when a
    key is sent, at each such site (`hold_automation` 3 to 4, `lift_hold` 4 to 5,
    `revoke_approval` and `revoke_registry_approval` 4 to 5, `resolve_review` 9 to 10,
    `record_outcome` 4 to 5, `record_feedback` 7 to 8, `erase_input` 8 to 9, and the others the
    plan lists). The ratchet records each rise with this reason.
  - An online action: two new exclusive sessions, `start` and `receipt` (two new ratchet sites).
    An offline action: none.
  - A replay: one or two reads.
  - A race with a stop: one more read back and one more acquisition of the lock, once.
  - `tests/baselines/round_trips.json` gains keyed, replay, start and receipt scenarios.
- **Recovery:** after a claimant crashes, its key answers `409` until its lease passes: up to
  137 s for a decision at the default deadline, 287 s at the longest, and an evaluation's bound
  for an evaluation. A request known to have committed nothing frees its key at once, keeping
  its ids for the resend.
- **Time:** an Ed25519 signature took 29 µs and a check 83 µs, measured at load 28, so these
  are upper bounds. The 10,000-request run's time is reported by its job.
- **Storage:** a key row is about 250 bytes, kept 24 hours. At stage 1's measured 185 decisions
  a second, that is at most about 16 million rows a day for a saturated deployment, purged in
  batches. A real deployment keeps far fewer.
- **A mark raise:** older releases are fenced, and going back is a restore.
- **Answers:** a replay is honest about what it cannot rebuild, so a client loses the drafts of
  a lost answer under `hash` or `encrypt`, and every token of a lost answer. The drafts are
  already with the reviewer where they were kept, and a token comes back by asking again.
- **Limits stated, not fixed:** rotating the input hash key forgets keys (section 2, point 1);
  a runner without the client relies on its clock for offline actions (section 4, point 3); a
  model provider called directly is asked again after a takeover (section 2, point 5).

## Acceptance, phase by phase

Each phase's tests are written first, in that phase's first commit, and seen to fail there. A
test of a later phase that must be on `main` earlier (the whole permanent scenario) is marked
`xfail(strict=True)` with the phase it waits for, so it fails the suite if it passes early and
must be unmarked when that phase merges. That is the only `xfail` in the suite. A phase is
done when its boxes are checked on both databases, the full suite and the browser suite pass,
and two reviewers who built none of it have checked it.

**Phase 1: the line (no mark).**

- [ ] First commit: `test_the_hold_line_through_two_instances`, failing, and
  `test_one_assignment_through_two_instances`, strict-xfail until phase 4.
- [ ] `tests/sim/protocol_model.py`: an explicit-state check of the protocol in Python (three
  claimants, so two takeovers; two parts; a lease; a crash at each step; one hold and one lift),
  checking every interleaving against "one commit per part, no automated write past a stop, a
  fenced claimant writes no chained row". It is bound to the code by the simulator's traces:
  every trace of the permanent scenario and of the `retries` job (claims, generations, commits
  and stops as observed events) is checked against the model's transition relation, as
  `notes/engineering.md` requires of a formal model that gates CI. This settles ADR-0031's
  deferred formal model: no TLA+, which would need Java in CI. The keyed parts of the model
  pass when phase 2 does; until then the trace check runs on phase 1's events.
- [ ] The stops in the opening read, with typed literals (`tests/test_write_literals.py`:
  anything but an organization id, an agent id or a digest is refused), each read only where
  it can change the write (section 1, point 1).
- [ ] An approval's expiry compared with the chained timestamp, with a chain whose head is later
  than the database's time (`tests/test_stops_moved.py`).
- [ ] `StopsMoved`, the earlier commit first, the rollback, and the rebuild.
  `tests/test_stops_moved.py` checks that:
  - for each stop kind (a hold, a registry approval revoked, a risk approval revoked, one
    expired), outcome, record, digest, `governance`, review status, actions and their reasons,
    held texts (notes and `output.held`), `drafts`, and `held_from` agree with a decision made
    under that stop from the start, field by field;
  - a HUMAN_REVIEW decision of an agent from a registry, whose draft would be released
    `with_decision`, is rebuilt when its registry approval is revoked in flight;
  - a BLOCK by a registry agent's own rule is rebuilt as HUMAN_REVIEW when its registry
    approval is revoked in flight; a refused input's BLOCK reads nothing;
  - a risk approval replaced in flight by another (the first revoked, a second in force) is a
    moved stop, rebuilt with the second's override; the opening read and `active_approval`
    pick the latest-expiring approval;
  - a cut commit, then a hold, then the retry: the AUTO answer, and no rebuild;
  - a third `StopsMoved` keeps its usage and is `DecisionUnrecorded`.
- [ ] `propose_action` reads the stops under its lock and passes `vouched` and `automating`, and
  a repeat is re-judged (`tests/test_action_decisions.py`: a repeat after a hold is `blocked,
  not_automated`; after the lift it is `released` again; a `with_decision` repeat after a
  registry approval's revocation is re-judged; a reviewer's release is unchanged).
- [ ] Ids drawn once per request, outside every retry: a hold whose cut commit committed, tried
  again, is one hold (`tests/test_hold.py`); a decision's and an action's ids likewise. The
  simulator's committed runs recorded again.
- [ ] The four seeds (`decide`, `authorize`, `cache`, `forgetting`) find nothing, on both
  databases, and their tests are turned to say so.
- [ ] `check_stop_order` in `core/audit/_order.py`, used by `audit verify`, the simulator and
  the daily checkpoint job, with decisions, automated and `with_decision` releases, and starts
  (once phase 3 adds them). `tests/test_reference_model.py` keeps its cases, and
  `tests/test_stop_order.py` (new) plants chains and runs `audit verify` on them:
  - an automated decision past a hold, one past a registry approval's revocation, a registry
    agent's rule BLOCK past one, and one past a risk approval's expiry: each flagged;
  - a revocation followed by a new `registry_agent.approved` for the same organization, agent
    and digest, then an automated decision: not flagged (the window ended);
  - an AUTO decision under a `governance` override fixed in configuration (no matching
    `governance.approved`): not flagged;
  - a chain written before this wave that holds a race, reported as `legacy`, never
    `audit.broken`.
- [ ] A planted fault PF-9: a write with its stops' check removed, found by its seed. (PF-8 is
  already taken: a chained row in a sibling statement.)
- [ ] Pins unchanged (`tests/test_writer_pin.py`), the demo's evaluation at 326 of 600, and
  the ratchet and round trips not raised: the stops are folded into existing statements.

**Phase 2: keys (with phases 3 and 4, one mark).** Begins only once ADR-0036 has merged.

- [ ] First commit: `tests/test_idempotency_routes.py`, `tests/test_replay_matrix.py` and
  `tests/test_idempotency.py`, failing.
- [ ] The migrations to `mendari-engine/4` and `mendari-registry/3`, with the pins recorded,
  and the older-releases job refusing the writes of every release before it.
- [ ] Reservation, fresh read on an empty result, fence, takeover (of a lapsed lease, a
  `released` row and a `partial` one), release on no effect (the row kept with its ids, or
  deleted where nothing upstream was asked), replay, parts and `partial`, each of the
  reservation, takeover and release outside what the request `kept`, on both databases, through PgBouncer in transaction mode
  (`tests/test_idempotency.py`). The test sends the same key concurrently, with a stale
  claimant paused past its lease and then resumed (it writes no chained row), and forces the
  READ COMMITTED interleaving.
- [ ] The route inventory over every deployment and the standalone registry app, with writing
  GETs measured; each keyed route sent twice with the answer dropped before and after its
  commit; each excluded route sent twice (`tests/test_idempotency_routes.py`).
- [ ] The replay matrix: each row of section 2, point 7, under each mode
  (`tests/test_replay_matrix.py`). It includes a `hash` and an `encrypt` database first run
  under `off` (their old notes are not opened), drafts after a review (`reviewed`), an erased
  decision (`410`), a busy store (`503`, never the work again), another fingerprint (`422`), a
  live lease (`409` with the remaining lease), and a replay at the daily cap's edge and with no
  model slot free (answered). A keyed decision that reserved and then met a busy store at its
  record is answered `503` with `Retry-After`, never `PartlyDone`; its row is `released` with
  its ids, and the resend takes it over and does the work with the same ids and upstream keys.
  A CDS replay by a derived key is charged by the guard but not per order.
- [ ] The upstream key: distinct for each slot, purpose, run and draw; byte-identical across
  `post_json`'s retry, the record's retry and a takeover (`tests/test_agent_provider.py`). The
  demo service and the starters deduplicate by it (`tests/test_agent_starters.py`). The guide
  and the contract say so.
- [ ] CDS `hookInstance` keys derived from the stable parts, a refreshed token decided anew,
  and feedback deduplicated per item. The registry's natural keys answer an identical resend
  as the first, and other bytes stay `409`.
- [ ] Keys and fingerprints in no log, span, metric or error (the canary). The access line
  gains `idempotency` (`new`, `replayed`, `conflict`, `mismatch`, `takeover`, `released`,
  `erased`), on its allow-list. The counters are `mendari.idempotency.*`.
- [ ] Retention purges expired rows in batches; a rotation of the input hash key forgets keys
  (`tests/test_hosted_data.py`, beside retention's batched purge; `tests/test_idempotency.py`).

**Phase 3: releases and receipts.**

- [ ] First commit: `tests/test_release_tokens.py` and `tests/test_effect_receipts.py`,
  failing.
- [ ] `mendari.release/1` in `mendari/release_format.py`: its claims, caps, `kid` patterns,
  algorithm names and trust rule (`tests/test_release_tokens.py`). The tests cover:
  - every cap at its edge, and a token whose parts are all at their caps;
  - a signature removed, a signature under a `kid` the entry does not hold, an algorithm the
    entry does not hold, another audience, an expired token, one past the 5 s skew, and a
    runner whose clock lags;
  - a replay carries no token, and a repeated ask gives a fresh one.
- [ ] The published key set, its introductions and its three-step rotation across two
  instances; the lifetime held by a test at 60 s and settable only down.
- [ ] The release key's settings (`MENDARI_RELEASE_KEY`, `MENDARI_RELEASE_NEXT_KEY`,
  `MENDARI_RELEASE_PREVIOUS_KEYS`, `MENDARI_RELEASE_TTL_S`) read in `settings.py` (a malformed
  one stops the server, as the checkpoint key's does); the installer generates the key
  (`install.py`) and the site passes it (`deploy/site/mendari-site`); each named in the
  settings tables of `docs/deploying-with-phi.md` and `docs/guides/install-at-your-site.md`
  (`tests/test_deploy.py`, `tests/test_site_install.py`).
- [ ] `ONLINE_EFFECTS` pinned, and `check_of` and `start_required` in the gate code, mutated.
- [ ] `start` and `receipt`, online actions only: who may (`aud`, the organization, the
  permission), one start for each action, a start refused under a stop, an offline action's
  start refused, starts with tokens off, the receipt's outcomes (a runner's after an
  administrator's `unknown`), and the system view's unresolved list
  (`tests/test_effect_receipts.py`).
- [ ] `check_stop_order` covers `action.started`; a planted fault PF-10, a start taken under a
  hold, found by its seed.
- [ ] `docs/security/effects.md`, held to the inventory of outbound calls; fail points in
  `hub/client.py` and `server/recalls.py`.

**Phase 4: the client and the proof.**

- [ ] First commit: `tests/test_client_contract.py`, failing.
- [ ] `mendari.client` on `mendari.retrying` and `mendari.release_format`, the stand-alone
  contract widened to the three, and `tests/test_client_contract.py`, tokens on and off: a
  keyed call retried past `TRIES` until its deadline, a `409` for a key in progress waited
  out, and a replay with its token `not_replayed` followed by a fresh ask, never refused as a
  downgrade.
- [ ] `hub/client.py` and the sandbox send keys; `retrying.py`'s docstring changed.
- [ ] The CI job `retries`: 10,000 requests on SQLite and 2,000 on Postgres, through the
  client, with answers dropped at random fail points and instances killed. It reports duplicate
  effects (0), decisions, releases and starts chained after a covering stop (0), the recovery
  time after a kill, and its minutes. Its traces are checked against the protocol model.
- [ ] `test_one_assignment_through_two_instances` unmarked, and passing.
- [ ] Statement 2 of the standard held, and statement 3's "still to hold" emptied. The threat
  model gains the replay, the release token and the runner's clock.
- [ ] `docs/guides/api.md`, `server/api_docs.py` and the agent contract rewritten for keys,
  replays, tokens and receipts. The changelog lists the `409`s that became replays, the CDS
  derived key and the per-item feedback key. ADR-0023 and the project's rule gain the client's
  sentence (section 7).
- [ ] Deployment evidence: the nightly order check runs on the hosted service, and its first
  result is recorded.

## What only someone outside the code can do

- **The hosted pooler.** As for ADR-0033, the owner runs the reservation's round trip, its
  fresh read and the fenced commit through the hosted pooler on a preview branch before phase 2
  merges, because `main` deploys.
- **The release key on the hosted service.** The operator sets `MENDARI_RELEASE_KEY` in
  Production and Preview. Until then tokens are off there, the system view says so, and online
  actions are still started by their id.
- **Upstream deduplication.** "One upstream execution" holds only for agent services that honour
  the key. Mendari's own services and starters do. A third party's is its author's, and the
  contract says so.

Nothing else waits on anyone.

## Not decided here

- **Group commit.** It waits for ADR-0033's trigger. What it must do with these predicates is
  stated in section 1, point 4: stops read per member before hashing, and any guard inside the
  statement guarding the whole group.
- **Naming the approval in a decision's record,** which would make the order check exact for
  risk approvals (section 1, point 8): a change of `decision.created` and a mark, for a record
  that needs it.
- **E5's tree, heads and inclusion receipts.** They will prove E4's events like any other.
- **Keys in a key manager.** E7, for the release key as for the checkpoint's.
- **A client in another language, and MCP over HTTP.** These are features
  (`notes/engineering.md`).
- **Whether a decision may be asked to "never be more automated on retry"** (the program's
  review, item 8): a change of policy, for a record of its own.

## What the design review found

One independent review in four lenses: the hold (H), idempotency (I), release tokens (T), and
cost, marks and operations (C). Each finding was checked again by a second reviewer, and only
those that held are listed. Where two findings were the same, one disposition answers both.
A focused re-check of the revised record then found N1 to N9, each checked against the code
before it was kept.

| # | Severity | Finding | Done |
|---|---|---|---|
| H1 | Important | A stop read before the insert pre-empts the look-up of a decision's own earlier commit: a 500 for a recorded decision | Section 1, point 2: `_recorded_already` of the original write runs first on `StopsMoved`; no fourth literal; test added |
| H2 | Important | The three stops treated as holds; a revoked registry approval changes `vouched`, a lapsed approval `governance` | Context and section 1, points 1, 2, 5 and 6: each stop rebuilt by what it changes, the registry approval read wherever a release depends on `vouched`, `propose_action` passes `vouched` |
| H3 | Important | Approval expiry writes no row; the record names no approval, so the order check could not be built as written | Section 1, points 1 and 8: expiry compared with the chained timestamp; the order check limited to what the chain proves (approver, reference, `governance.approved`'s `expires_at`); the record left unchanged and the exact form named under Not decided; checkpoint seed extended to approvals |
| H4 | Important | "No statement added" under the lock is false for `propose_action` and the one-write routes | Section 1, point 5 folds the stops into `_decision`'s `SELECT`; the one-write sites' +1 stated by name in the costs and recorded in the ratchet |
| H5 | Important | `start` for every action is the rejected "every effect online" | Section 5: start and receipt for online effects only; offline actions take neither; costs stated |
| H6 | Important | Per-member predicates do not fit a pre-hashed group | Section 1, point 4: stops read per member before hashing; a guard inside the statement guards the whole group |
| H7 | Nit | The order check left out `action.started` | Section 1, point 8; phase 3 adds it and PF-10 |
| H8 | Nit | A shadow decision never rebuilt, so `held_from` never recomputed | Section 1, point 1: a shadow decision whose `held_from` is AUTO checks the stops |
| I1 | Important | One `state` per row cannot commit several effects | Section 2, points 4 and 5: `idempotency_parts`, a fence per part, the parent committed with its last part, `partial` for a request that stopped part way; in the protocol model |
| I2 | Important | Ids "from the reservation" had no column | Section 2, point 4: `ids` drawn at insert and never changed; section 3: byte-identical upstream keys across a takeover, tested |
| I3 | Important | A request that ends without an effect left its row reserved for the whole lease | Section 2, point 5: given back by one fenced statement when nothing was done (since N2, the row kept with its ids and set `released`); never when unknown; `Retry-After` the remaining lease; client deadline above the lease |
| I4 | Important | Erasure would scan unindexed ids under the chain's lock | Section 2, point 7: erasure writes nothing to the key tables; a replay reads the record and answers `410` |
| I5 | Important | More than seven GETs write (`input.read`); a fixed list cannot catch a new one | Context lists them; section 6 excludes them as reads and measures writing GETs; the standalone registry app walked |
| I6 | Important | The guard spends cap and rate on a replay, and can shed it | Section 2, point 6: the guard looks the key up first and lets a replay through uncharged; tested at the cap's edge |
| I7 | Important | A CDS key derived from `hookInstance` with a whole-body fingerprint turns today's calls into `422` | Section 6: stable parts only; a derived key's mismatch is decided anew; feedback deduplicated per item; the changes named for the changelog |
| I8 | Important | `INSERT … ON CONFLICT DO NOTHING` under READ COMMITTED can return neither row | Section 2, point 4: a fresh read on an empty result, never "no row"; a `503` if still nothing; a forced-interleaving test, direct and pooled |
| I9 | Nit | The usage ledger claim was wrong: a fenced claimant's usage was dropped | Section 2, point 5: usage rows unfenced, so ledger and budget agree; text corrected |
| I10 | Nit | "Outside the lock" is false on SQLite; takeover inside a longer transaction | Section 2, point 4: the SQLite cost stated and measured; reservation, takeover and release each alone in its transaction |
| I11 | Nit | `key_hash` changes when the input hash key rotates | Section 2, point 1: stated as a limit with its reason (no previous key is kept; a new secret is not worth it), the runbook's rotation step, a test |
| I12 | Nit | Drafts mislabelled `sealed` for plain notes; drafts replayed after a verdict | Section 2, point 7: `not_kept` for plain notes outside `off`; `reviewed` once a verdict is given |
| I13 | Nit | "Four POSTs are reads" against five listed; ADR-0036 only proposed | Context says five; phase 2 waits for ADR-0036, named in the plan's order |
| T1 | Important | A token "re-made byte for byte" contradicts a random salt kept nowhere | Section 4, point 4: a replay never carries a token (`not_replayed`); a repeated ask gives a fresh one. A derived salt was not taken: a decision's arguments come from the agent, not the request, and are not kept under `hash` |
| T2 | Important | Start and receipt for every action through the client | As H5 |
| T3 | Important | Rotation breaks a pinned client or makes the pin meaningless | Section 4, point 5: a next-key slot, signed introductions as in ADR-0035, previous keys kept 30 days; the client follows introductions only (section 7); tested across two instances |
| T4 | Important | The 65 s bound is on Mendari's clock, checked on the runner's | Section 4, point 3: the client judges age on its monotonic clock as well; the clock assumption stated for other runners; a skewed-clock test |
| T5 | Important | `aud` is a chain name (an email), and start and receipt bind no caller | `aud` and the key scope use `Principal.id`; section 5 names who may start and report, and checks `aud` |
| T6 | Important | Fail points do not cover every outbound call | Section 5: the list held to an inventory of outbound HTTP calls in the syntax tree; fail points added to `hub/client.py` and `server/recalls.py` |
| T7 | Important | `check_stop_order` does not check starts (the `DECISION_KINDS` half refuted) | As H7; Migration notes that `audit_fhir`'s list is held equal to `DECISION_KINDS` |
| T8 | Nit | `ONLINE_EFFECTS` alone is not measured by mutation | Section 4, point 3: `check_of` and `start_required` in `core/policy.py`, mutated; the constant pinned |
| T9 | Nit | `EdDSA` is deprecated by RFC 9864; the JOSE ML-DSA name fixes an empty context | Section 4, point 2: `Ed25519`; `ML-DSA-65` with the empty context, a stated exception to ADR-0035 point 2; checked again when built |
| T10 | Nit | Caps inconsistent (4 × 4,500 > 16 KiB); junk signatures; `args` not framed | Section 4, point 2: 2 signatures, unknown `kid`s refused, the token cap above the sum; `args` length-prefixed |
| T11 | Nit | Online actions with tokens off unstated | Section 4, points 3 and 5: `check` in the answer; start by action id with tokens off; client never runs an online action without a start |
| T12 | Nit | An operator's `unknown` was final; who may record it; "runs none" wording | Section 5: a runner's outcome follows `unknown`; an administrator records it; section 7 and phase 4 for ADR-0023's and the project rule's wording (this change touches only the two design documents) |
| C1 | Important | Start for every action | As H5 |
| C2 | Important | The ratchet rises at `propose_action` and the one-write sites | As H4 |
| C3 | Important | Random salt against a byte-for-byte replay | As T1 |
| C4 | Important | Phase 1's order check would page `audit.broken` for races older writers made | Section 1, point 8: its own class `order`, `legacy` before `mendari-engine/4`, an alert of its own after; tested with an old chain |
| C5 | Important | The long lease and the client's deadline | Section 2, point 5: the lease kept, with why and its recovery time; `Retry-After` the remaining lease; section 7's deadline above the longest lease; recovery time reported |
| C6 | Important | On SQLite the reservation is a second write under the one lock; ADR-0036 not a precondition | As I10 and I13 |
| C7 | Important | Phase 0's tests could pass only after phases 2 to 4 | Acceptance: each phase's tests in its own first commit; the scenario split, its whole part strict-xfail until phase 4 |
| C8 | Important | Pinning without introductions; a stripped token | As T3; section 7: a client that has seen tokens refuses a release without one |
| C9 | Important | A second verifier; a narrow contract; `retrying.py` ignored | `mendari/release_format.py` shared; the client, it and `retrying` in the stand-alone contract; the client built on `Retrying`; Mendari's own clients send keys |
| C10 | Nit | The Python model is not bound to the code; two claimants miss a second takeover | Phase 1: bound by the simulator's traces, per `notes/engineering.md`; three claimants, two parts; the citation corrected |
| C11 | Nit | Ids drawn once in phase 1 in the plan, phase 2 in the record | Phase 1, with the seeds recorded again; recorded again in phase 2 only if the draw order moves |
| C12 | Nit | "0.3.3 and before" hard-coded | Migration: every release before the raise; `older.py` gains 0.3.3 and any phase-1 release |
| C13 | Nit | Start for an online action with tokens off | As T11 |
| — | Own check | PF-8 was already taken (`a_chained_row_in_a_sibling`) | The new planted faults are PF-9 (the stops' check removed) and PF-10 (a start under a hold) |
| N1 | Important | The reservation's commit makes `kept()` true, so `answered` turns a later `StoreBusy` into `PartlyDone` with no `Retry-After`: a keyed decision that met a busy store after reserving could never be retried | Section 2, point 4: reservation, takeover and release run inside `repeatable()`; a busy store after the reservation is `503` with `Retry-After`, and the resend does the work; in `tests/test_replay_matrix.py` |
| N2 | Important | Giving a reservation back by deleting its row drops its ids, and so the stable upstream keys, after the agent's service was already asked | Section 2, point 5: the row is kept with its ids and set `released`; a resend takes it over at once with the same ids; deleted only where nothing upstream was asked. The `released` state is in the table and in point 6's answers |
| N3 | Nit | The takeover's `WHERE` missed `partial` rows, which point 5 said are taken at once | Section 2, point 5: `WHERE (state = 'reserved' AND lease_until < now()) OR state IN ('partial', 'released')` |
| N4 | Nit | The client refused a replay without its token as a downgrade; `Retrying` stops at `TRIES`, short of a lease; a `409` in progress was not clearly retried | Section 7: a `not_replayed` token is no downgrade, and the client asks again with a fresh key (the natural repeat re-judges and gives a fresh token); a keyed call follows the deadline, not `TRIES`, `409` included; phase 4's test covers each |
| N5 | Nit | `approve_registry_agent` can approve a digest again after a revocation, so the order check would flag every automated decision after the re-approval | Section 1, point 8: a revocation's window ends at the next `registry_agent.approved` for the same organization, agent and digest; a planted chain in `tests/test_stop_order.py` |
| N6 | Nit | The risk approval read under the lock was not defined (several rows can be in force); an approval swapped in flight went unseen; the order check flagged a configured override, which has no `governance.approved`, as lapsed | Section 1, point 1: the latest-expiring approval in force, `active_approval` ordered the same; another id than the one decided under is a moved stop. Point 8: flagged only where at least one matching approval exists and all have lapsed. Tests for each |
| N7 | Nit | A registry agent's rule BLOCK, which `blocks_to_person` sends to a person when it is not vouched for, did not read the registry approval, so a revocation in flight let the BLOCK stand unseen | Read, not excepted: section 1, point 1 reads the registry approval for a registry agent's rule BLOCK (a BLOCK is final and seen by nobody, so it is automation in effect; one subquery on those writes only); point 8 flags such a BLOCK after a revocation; `tests/test_stops_moved.py` |
| N8 | Nit | The guard cannot see a CDS key derived from `hookInstance`, and the route's per-order charge was not addressed | Section 2, point 6 and section 6: such a replay is charged by the guard and can be shed (send the header to avoid it); the route's per-order `charge` is skipped on a replay; tested |
| N9 | Nit | (a) Section 6's receipt row contradicted section 5 on a runner's outcome after `unknown`; (b) `_recorded_already` checks the write this try carried, not "the original"; (c) `tests/test_audit_verify.py` and `tests/test_retention.py` do not exist; (d) phase 3 left out the release key's settings | (a) the row matches section 5; (b) section 1, point 2 reworded; (c) the order chains in `tests/test_stop_order.py` (new), the purge in `tests/test_hosted_data.py` beside retention's batched purge; (d) phase 3 names the four settings in `settings.py`, `install.py`, `deploy/site/mendari-site` and both settings tables, held by `tests/test_deploy.py` and `tests/test_site_install.py` |

## Alternatives considered

- **Store each answer and replay it byte for byte** (Stripe's model). Rejected: it keeps the
  drafts, the arguments, the evidence and the secrets shown once, against `hash`, `encrypt` and
  erasure. A rebuilt replay says what it lacks.
- **A stop revision number, compared at the write.** Rejected: any hold anywhere would cap
  in-flight decisions of every organization, which is a channel between tenants. The covering
  check is exact and costs subqueries where they can change the write.
- **Rebuild under the lock.** Rejected: re-sealing notes under the lock undoes ADR-0033's
  sealing before the lock. A race costs one more acquisition instead.
- **"Already recorded" as a fact of the opening read.** Not taken: it needs a fourth typed
  literal and a subquery on every automating write, for a case that only the `StopsMoved` path
  meets. A read back on that path costs nothing elsewhere.
- **Reserve under the chain's lock** for routes that work before their write. Rejected: a busy
  chain would refuse keys before any work, and ADR-0036 keeps unchained writes off the chain's
  writers. Routes whose only work is one write do reserve inside it (one statement more).
- **A short lease renewed by a heartbeat.** Not taken: it finds a crash sooner, but takes over
  claimants that only paused, and each takeover asks an upstream that may not deduplicate
  (section 2, point 5).
- **A fresh key upstream for each decision, or one for the whole request.** The first loses
  deduplication on a retry. The second collapses `repeat`'s independent runs into one.
- **A token made again on a replay, from a salt derived from the release key.** Not taken: a
  decision's arguments come from the agent's answer, not the request, and are not kept under
  `hash` or opened under `encrypt`. Asking again gives a fresh token and judges the stops now.
- **JWS compact serialization, or a JWT library.** Compact carries one signature, so ADR-0035's
  hybrid would need a new format later. A library would add a dependency for a few lines over
  pyca/cryptography.
- **Tokens that live 5 or 15 minutes.** Rejected: the lifetime is the window a hold leaves open
  for a reversible action, and a runner asks right before it acts.
- **Every effect online.** Rejected: it would put two sessions under the chain's lock after every
  reversible action's release, for effects a person can correct. Only `contact` and `order` are
  online (section 5).
- **A TLA+ model.** Not adopted (phase 1). `notes/engineering.md` gates CI only on a formal model
  the simulator's traces can be checked against; ADR-0031 (Alternatives) deferred the model to
  this record. An exhaustive Python model, checked against those traces, meets that rule with no
  new dependency in CI.
