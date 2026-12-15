# Finish E4 with a replay for each write

Design for review, 2026-12-12. Baseline `049d2e96`. This is a proposal, including the
limited changes to [ADR-0037](../../docs/decisions/ADR-0037-the-retry-contract.md) below.
It changes no route, release or policy.

Start with the [existing retry defects](#what-remains) and
[transaction rules](#use-the-existing-transaction-machinery). The route
tables cover [decisions and hooks](#decisions-and-cds-hooks),
[reviews and grades](#reviews-feedback-erasure-and-grades),
[governance and evaluations](#governance-connections-and-evaluation),
[the store](#the-organizations-agent-store), [accounts](#accounts) and
[the registry](#registry-administration). The last sections give the
[proposed ADR changes](#proposed-clarification-to-adr-0037) and
[delivery gates](#deliver-and-verify-in-this-order).

## What remains

Close statement 2 of [the engineering standard](../../docs/engineering-standard.md).
A retry must tell the caller which operation committed, even when the object has
changed since. Preventing a second write is half the job. A second `404`, a new
slice of an existing job, or today's state of the same object can all give the
wrong answer after a lost response.

The stop checks under the lock, re-judging a fresh ask, signed releases, one online
start, receipts, the Python runner, the two-instance scenario and the retries job
already exist. Keep those tests. Statement 3 and the [E4 build log](e4-retry-contract.md)
record the hosted trial, key setup and December 9–11 checkpoint evidence. There is
no deployment step in this design. A model-free rerun of policy from a historic
decision belongs to E6. This work never runs policy to recreate a committed answer.

**Fix the action replay first.** On the synthetic `actions-mini` fixture I made
an AUTO decision, set a covering hold, then asked for its existing
`send_template` proposal twice with one fresh key. The first HTTP answer said
`blocked / not_automated`. The replay said **`released / automated`**, with
signing on and off. Neither request started or ran an effect. With signing on
there was no replayed token. This is a wrong answer even though there is still
only one proposal. Keep the existing stop and online-start checks.

`_Review.propose_action` re-judges a natural repeat under the lock, then
commits only the action and decision ids for the new key. `replay_action`
reads the original `action.proposed`. That event predates the keyed ask and
cannot prove its disposition. Commit the closed disposition, reason and check
of **this ask** with the key, including the key-only repeat branch. Rebuild
immutable fields from the proposal and use those facts on replay. Test held
then reviewed, released then stopped, a lift and a further fresh ask. For old
keys lacking a provable answer, fail closed with a terminal conflict and
require a fresh ask. Never infer authority from an old release. Inspect the
analogous no-op in `record_receipt`, where an equal receipt returns before
binding the new key. Record the key alone there against the existing receipt,
keeping the runner's final outcome after an administrator's unknown.

**Keep a busy hold keyed.** With a first keyed hold committed, I injected
`StoreBusy` only at `IdempotencyKeys.look_up` on a resend. Both requests
returned `201` with different ids. Two holds remained and a third normal
request found only the first by key. `Idempotency._busy` currently runs
this route unkeyed. Preserve the hold's priority and `HOLD_TRIES_S` retry
budget by going straight to its guarded in-write claim when the preliminary
lookup is busy. Read the existing identity, fingerprint, status and hold in
the writer's opening where necessary. A hit can then be answered even if
readers stay busy. Keep the final conflict guard for races. Do not generate
an unkeyed second hold when settling a key race. Test that one lift suffices.

### Count the routes in the checkout

I walked the FastAPI routes locally, including mounts, against
`src/mendari/server/idempotency.py::ROUTES`. I used the synthetic SQLite worlds in
`tests/support/contract_world.py` with network access refused, then the registry
world with Backend Services on and a configured synthetic registry URL. I also
walked `create_registry_app` alone, prefixing its paths with `/registry` for
comparison. The standalone seven are the same seven operations.

| Inventory | Pre-reserved | In the write | Pending | Natural | Excluded | Total |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| POST, PUT, PATCH, DELETE | 1 | 5 | 59 | 12 | 12 | 89 |
| Listed GETs | 0 | 0 | 0 | 6 | 10 | 16 |
| All listed | 1 | 5 | 59 | 18 | 22 | 105 |

The four usual worlds expose 38, 38, 47 and 84 writes. Together they miss
`POST /auth/token`, the three `/api/auth/clients` operations and `POST /api/store/pulls`.
The expanded walk found no missing writes or stale entries. The current test checks
one direction per world, measures documented GETs in open and memberships modes
only, and accepts `pending` with a reason. The table's docstring promises more.
Run the expanded walk in both directions, include hidden routes and directly call
the scheduled GETs with a test credential. Check reader, author, registry and
signed-in variants, with data that causes a write. Measure table changes as well as
chain growth, including the registry. Keep a narrow list for normal session and
limiter bookkeeping. Reconcile method **and** template, both registry mounts, and
the union of the OpenAPI documents. Never remove a row to get a passing count.

Control unrelated writers during the measurement. A synthetic pass over
114 documented registry-world GETs attributed changes in registry log
tables to site review and search. Repeating with `RegistryLog.start` paused
removed both apparent writes. Neither that controlled pass nor the 63
claims-world GETs showed an unlisted change. Exercise the integrator in
its own tests. Avoid an exemption for whole log tables.

Of the 59, 16 concern decisions, clinical records, governance, connections and
evaluations, 17 the agent store, 13 accounts and 13 registry administration.
Each has one row below. The plan uses 42 in-write claims, nine reservations
before work and eight route-specific protocols. A dataset supplied by upload
also follows the upload protocol. All 59 currently refuse a supplied key with
`400` when the request reaches the middleware. Keep that refusal until the
operation works end to end. There are also gaps outside those 59.

* In an offline registry world I sent identical requests twice with the same
  header using `tests/test_openapi_contract.py::request_for`. Both CDS feedback
  responses were `200` and there were **two** `card.feedback` events. Both notice
  acknowledgements said true. Archive publication, report submission, yank and
  ticket creation went from `201` to `409`, withdrawal from `200` to `409`.
  A live publisher evaluation and a public key registration each gave `201`
  twice. None had the replay header. Natural routes bypass the middleware.
* The six enabled writes are JSON decide, action ask, start, receipt, hold and
  lift. The drop tests enumerate those six, and the internal commit cuts in
  `test_client_contract.py` select four. Passing them cannot prove another route.
* The 10,000/2,000-request job exercises a runner. Coverage of the other
  applications needs its own evidence.
  [The program](../engineering.md) and the original plan still call for the
  keyed benchmark on SQLite and Postgres. E3's keyed load measurements and the
  round-trip scenarios are useful baselines but do not run that benchmark.

### A prerequisite found while checking this design

The existing SQLite retry, replay, client and stop tests passed. The broader
check found **three failures** in `tests/test_lock_tables.py` at this baseline.
The source inventory misses E5's runtime table selection. This affects its
account of `settings` and all four engine log tables. It does not demonstrate
a lock violation. Restore the inventory before using its results to judge E4.

* In `BUILT_AT_RUN_TIME` account for the SELECTs using `NEWEST_HEAD` in
  `newest_head` and `Receipts.find`, and `self._idle_read` in
  `Integrator._resting`.
* Map the four dynamic inserts in `Integrator._built` (leaves, tiles, heads,
  settings) and one in `walked.written` to the actual table pairs in
  `core/log/__init__.py`'s ENGINE and REGISTRY layouts. Supply these in
  `SPELLED` as well. Passing those five mappings to `read_package` in memory
  recovered all the expected mixed-use tables and settings writers without
  adding an exception. Keep the negative tests for an unaccounted write.

These checks used synthetic local fixtures. Postgres, PgBouncer and deployment
checks below remain implementation gates.

## Use the existing transaction machinery

Paths below are relative to `src/mendari/` unless they name a repository directory.
Keep `ROUTES` as the inventory. Give a route a store, a result kind, status, claim
strategy and, only where necessary, a validator and response builder. Dispatch on
the trusted method and template. Check the stored route, result kind and number
and types of references before following any. Keep old result kinds readable.
A response builder needs the authenticated request context and the row. Today's
`Replayer(KeyRow)`, JSON-only `_replay`, `ids(kind)`, `endswith("/decide")` lease
choice and early return when the header is absent cannot express every route.
Split those few decisions out. Keep the ordinary case cheap.

### Identity and admission

1. Keep origin, credentials, permission, scopes, notice, organization pin, body
   bounds and protocol media checks in force. Check current **read authority for
   this answer** before exposing a row, including the route's own person, owner,
   reviewer, labeller, operator or launch checks. Factor those checks out of the
   handler where the middleware would skip them. A consumed invite, a resolved
   review and a retired draft are state of the operation, separate from permission
   to see its result. Never turn an authorization denial into a replay.
2. Use the verified organization and opaque `Principal.id` for both the guard and
   the write. Keep `actor` and `tenancy.requester()` for audit attribution. An
   email, a token and a cookie are unsuitable key identities. Open mode alone
   shares `default` and `open` and needs unguessable keys. An authenticated person
   with no organization acts for nobody. The two joining routes below need their
   own scope. Bind every result read by organization and object relationship,
   including a join through the parent for events and notes. Do this explicitly
   even where an existing helper reads only by globally unique id. For an
   authorized cross-organization review, distinguish the acting registry review
   organization from the target's owner.
3. Parse a single header with `parse_key`. Preserve the 1–255 printable ASCII
   bound, quoted and legacy forms, and a non-echoing `400`. Use `derived_key`,
   `key_hash` and a length-framed fingerprint of method, template, actual path
   parameters, semantic query and canonical JSON or the exact bytes of a binary
   operation. Force bytes for archives and parts. Preserve repeated values where
   order matters and the effective `after` and shadow headers. Reject ambiguous
   duplicate headers. Validate a launch pin and bind the resolved launch even
   without a pin. Authenticate refreshed credentials separately. Request IDs,
   trace headers, receipt wait preference and answer salt never select a new
   effect. Keep the original fingerprint algorithm readable for live keys.
4. Separate what the caller sent from what the server resolved. Bind the latter
   at reservation, or by a fenced update before the first dependent call. For
   work that can resume, pin the agent id, version **and digest**, promotion,
   dataset digest, selected provider configuration, mapping/site declaration
   and connection revision where used. Use opaque ids or domain-separated
   commitments. Do not put the currently served digest in the lookup key. A
   later promotion must still find the old answer. Resume only the same work
   with current authorization and stops. If it cannot be established, give a
   stable conflict without `Retry-After` and name the reconciliation path. Never
   silently run a replacement version or send changed input under an old upstream
   key. A committed result is read using its recorded identity.
5. Keep the indexed header lookup in `guard.admit` after sign-in and before
   charging. Route it to the correct store. A committed or live match goes on
   uncharged for validation and replay or conflict only. A request admitted
   free must re-enter admission before any new work if its row changes. E3
   reserves capacity early for known API keys, so a full process can still give
   a retryable `503` before lookup. Release the reservation on a hit. A busy
   lookup is no permission to work. Preserve the hold's special availability
   rule through the guarded writer path above.

### Three ways to commit

| Choice | Use it when | Implementation and failure boundary |
| --- | --- | --- |
| **I** | One local transaction owns the result. Earlier validation or bounded reads have no independent effect. | Follow `_Governance.hold_automation` and `_Review.propose_action`. Append the clock read to the opening. Insert the key as committed with the exact status and references as the one guard of `commit_with`. Settle after it returns. A successful no-op writes the key alone. |
| **R** | A fetch, paid work, expensive staging or a service call precedes a single result. | Reserve on the owning store's counters pool, in `repeatable()`, before that work. Draw ids once. The effect's own transaction uses `Claim.guard()` to change that reservation to committed. A fenced claimant keeps no result. |
| **P** | Several commits, a session transition, a one-use proof or an external protocol needs special handling. | Use the specific rules below. A middleware response capture or an independent key write after the handler is never the commit point. |

For I and R, factor the small operations in `core/audit/_replay.py` into a helper
on the claim or its `IdempotencyKeys`. Supply the exact result kind, backend and
namespace. Several audit mixins inherit `_Chain` directly and the registry has
its own `Opening`. Do not force them to inherit a decision replayer. Append the
key reads separately from positional result sets, particularly the two passed
to `_sealing_refused`. Stage every event before one explicit `commit_with`.
`Session._planned` conditions staged events on the guard automatically. It does
**not** condition the other writes. Apply `when=GUARD` to every business insert,
update, delete, sibling note, epoch mark, quota increment, state change and
result reference. Usage for work actually performed stays independent. Preserve
existing comparison predicates and expected counts. There is at most one guard.
Compose it with the existing ownership test or keep that test in the locked
opening. Never silently overwrite a condition.

Keep ADR-0033/0036/0038's bounded opening, one statement with COMMIT under the
chain lock, and invariant W. No late query under the lock, session inside a
session, remote work or archive bytes there. Use the current unchained pool for
jobs, uploads, staging and purge. An unchained writer touching a key row sends
that write with COMMIT, without holding a key lock across client work. SQLite
serializes writers with `BEGIN IMMEDIATE`. The old plan's per-site increases
in statements predate these conversions.

### Races to close before enabling more routes

* A second I request can miss the key, wait for the lock, then fail an
  already-resolved, absent or duplicate-object check **before it tries the
  guard**. Include a scoped key-exists check in the same opening as the clock
  ahead of mutable preconditions. Raise `KeyRaced` and settle from a fresh
  read outside the transaction. For an earlier state-dependent refusal in the
  route, recheck the key before returning that refusal. Keep the guard for
  concurrent requests in different lock domains. Exercise this on lift and
  start too. A lost owner sets `raced` or `fenced` and discards its tentative
  answer. Recheck the fingerprint after every fresh read, including takeover.
* Carry the existing random `claim` in `Claim`. Compare it **and** generation,
  scope, expected state and live key lifetime on commit, release, partial,
  forget and takeover. Tie takeover to the row observed and check the returned
  claim, route and fingerprint. Generation alone restarts at zero after a
  deletion. On synthetic SQLite I reserved, forgot and reserved the same key
  again. The old generation-zero claim successfully released the new row.
  The replacement has a different claim token already. Test expiry plus purge
  plus reinsertion and a late worker, as well as the simple takeover race.
* Keep the fresh READ COMMITTED read after an empty reservation. Distinguish
  a short guard from a count divergence. Bound retries as in `_Keyed.settle`.
  An explicit mismatch is `422`, a live claim is `409` with 1–30 seconds of
  `Retry-After`, an unreadable or unsettled row is `503` with a retry time when
  safe. A terminal business conflict has no retry time. Fail the route
  inventory on a missing builder. Keep the existing terminal `410` for an
  irrecoverable result reference, distinguish it internally from confirmed
  erasure, and never run the work again to repair a reference.
* Use the database's resolution of a cut COMMIT first. On an unknown outcome,
  preserve the reservation, consult the authoritative row and let the lease
  cover uncertainty. Do not run today's unconditional exception cleanup.
  Only a known abort with zero progress may release immediately, retaining ids
  after a possible upstream call. Forget only if no upstream, paid work or
  part could have happened. Preserve ADR-0029's `keeping`, `PartlyDone` and
  paid-call refusals. Only genuinely repeatable steps belong in `repeatable()`.
* Define a real bound per route, including fetch, workers, all parts, saving
  and read-back. The live JSON decision already has a deadline plus margins.
  `$decide`, a multi-order call and an evaluation need explicit choices.
  One case's deadline and the fallback 60 seconds do not bound a whole run.
  Bound keyed long work by an absolute request budget with room to settle,
  enforce it at calls and between cases, add recovery margin to the lease,
  and give the client longer than that lease plus a useful retry. Stay inside
  key retention. No hidden extension of a job's slice. Measure each bound.

### What the database may remember

Use the existing key tables first. Store references to immutable rows, with
`status` and a versioned `result_kind`. `ids` is space-delimited. Restrict it to
fixed, validated server ids and hashes. Never pack an answer, arbitrary strings
or a list of user-supplied ids into it. For a non-unique event such as an
outcome, use its **predecessor hash** as an indexed locator. Both chains have a
unique index on `prev_hash`. The hash is known while staging, unlike `seq`, which
arrives after COMMIT and can be absent after a cut. Return a reference from
`_append_many` or `record_event`, then verify subject, kind, organization and
event hash at replay. For a group, record boundary hashes and count, and verify
the contiguous range. This needs no new event or payload key. For a reserved
operation keep the ids drawn up front and put late-bound references beside them.

Some answers have no immutable source. Add only the missing facts, with typed
columns, in the database that commits them. Give each such reservation a stable
random operation id in `ids`, independent of the changing ownership token.
Scope any detail row by organization, principal and operation id, plus ordinal
for a part. Index expiry, set it to the parent's original expiry, and insert or
update the facts under the **same** guard. A new use of an expired key draws a
different id. A minimal first migration needs only the facts proven necessary
by the tests below. Examples include a grading count, an erasure time and the
coordinates of one job step. Keep short, closed values with range checks.
Use route-specific tables for a slice or a test run if their lifecycle differs.
Avoid a generic JSON or HTTP cache. Remove detail rows in bounded batches with
their expired keys, including abandoned operations. Purge the registry's keys
on mounted and standalone deployments. The engine's `_Retention.purge_keys`
currently opens the engine tables only.

Keep the 24-hour lifetime from reservation, capped by retention (configured in
whole days, minimum one today). Expiry uses database time even before purge.
Input hash key rotation forgets earlier keys. Coordinate all instances and
quiesce keyed traffic per the runbook. Keep the hash key across the rollout.
An expired key, a key sent under another principal or organization, or a resend
across that rotation can start new work. Document these limits for callers.

* Rebuild the **first operation's** status and public fields. Return
  `Idempotent-Replayed: true`, a bodyless `204` where applicable, and for ordinary
  JSON a typed `replay.complete` and `replay.unavailable` with field paths. No
  fresh object state, substitute secret, session cookie or repeated side effect.
  For a dynamic field whose original value cannot safely be proven, omit it
  and say `not_kept`. A `410` means the underlying content is gone, never a
  miss to execute again. Check `input.erased` and retention's `input.purged`,
  with a consistent snapshot of record, events, review status and notes. A
  separately erased note is `erased`. The erasure's own metadata remains valid.
* Follow ADR-0027 and ADR-0037 §2.7. Under `off` allow only what the original
  route returned and still retains. A pending draft may come from a plain note.
  After review it is `reviewed` and plain arguments are withheld. Under
  `encrypt` mark sealed evidence, notes and arguments `sealed`. Under `hash`
  mark missing material `not_kept`. Never open sealed content or expose plain
  text left by a previous mode, including old in-record evidence. Keep the
  existing rejection of a new free-text review or feedback note under `hash`.
  Never put an input back into a replay. Read the public projection in a
  `Backend.snapshot` without invoking the privileged input reader. A replay
  appends no `input.read`. A genuine new read must still be audited.
* A release token is `not_replayed`. A fresh ask re-judges stops. An API
  credential, invitation link, publisher token or ticket submission secret is
  `shown_once` under its actual field name. After loss, revoke or withdraw and
  issue afresh as applicable. Keep keys, claims, fingerprints, salts, headers,
  case data, comments, addresses and one-time values out of telemetry and
  errors. Use the existing low-cardinality outcomes only.

## Decisions and CDS Hooks

The last column of each table gives a falsifying test to add **in addition** to
the common contract tests. Numbers are the successful HTTP statuses. Paths are
the real templates, with one row per pending operation.

| Method and template | Plan | Atomic write and replay | Test |
| --- | --- | --- | --- |
| `POST /api/agents/{namespace}/{name}/fhir/decide` | R 200 | `decide_routes.decide_fhir` → `Decision.decide_fhir` → `_Decisions.record`. One reserved decision id. Rebuild the nested decision, proposed work Task, notice and receipt. | Retry a linked shadow decision after review, after a new promotion and after erasure. Compare the committed decision view. |
| `POST /fhir/$decide` | R 200 | `fhir_routes.fhir_decide` uses the same record. Bind the Parameters agent, optional version, data and focus. Rebuild `decide_op.response` as a collection Bundle with the original ids and creation Provenance. | Drop the first Bundle, then retry after a later outcome. Check references, refusal findings, media type, and busy Provenance read-back. |
| `POST /api/smart/decide` | R 200 | `smart_routes.smart_decide` → `decide_for` → the same record. Pin the resolved launch and focus before any EHR read. Same JSON envelope as FHIR decide. | Same clinician, different patient or replacement launch, with and without the pin. A valid retry makes zero EHR or provider calls. |
| `POST /cds-services/{service_id}` | P 200 | `decide_routes.cds_invoke` → `cds_hooks.invoke`. Reserve an ordered plan once, commit each decision with its part and the last with the parent. Rebuild cards in that order. | Kill after each part including the last. Mix visible and suppressed cards, an unreadable record, a concurrent retry and a hold. |

### Return the right work item

* Reuse `Decision.decide`'s reserved id and `_Decisions`' guarded record,
  including the stop read, rebuild, usage and earlier-commit check. Separate
  the decision **claim** from the HTTP representation. A new result kind alone
  would bypass both calls to `claimed("decision")`. Pass an explicit decision
  claim or expose a narrowly scoped child for this one decision. Storeless
  evaluation cases must never inherit that decision id.
* Project from `replay_decision` and the creation history. Factor out the
  fields used by `FhirAdapter.to_task`, `decide_op.response` and
  `cds_hooks.card`. Preserve ordering and rounding. In particular `rejected`,
  schema problems, unreadable keys, limitations and the presence of an empty
  action list are in-memory distinctions. Derive them from durable structured
  evidence where possible. Otherwise commit the minimal flags, ordinals and
  closed reason codes required, and omit unretained detail. Never infer an
  input rejection from every BLOCK or parse policy prose. Resolve the original
  mapping, templates and label displays by exact digest. If unavailable, retain
  the decision identity and give an explicit incomplete result. Never use the
  current agent's descriptions to word another version's answer.
* The proposed Task can have `for`, `focus`, a performer and references into
  the supplied Bundle. The served Task represents the decision and changes
  after review (ADR-0003). It cannot substitute for the proposal. Use only
  references deterministically recoverable from the authenticated, matched
  request in memory, from the same validated SMART launch, or from stable CDS
  context. No new stored patient or resource ids, URL, prefetch or linked
  resource. No re-fetch to fill a hole. Preserve redacted issue labels and
  avoid reintroducing text in reasons. If the work item cannot be bound safely,
  omit it explicitly, never offer an untargeted action. Test against
  `test_no_text_in_fhir_answers.py` in every supported mode.
* FHIR JSON and SMART first answers use `answering_of(outputs=False)`.
  No drafts, newly minted tokens or extra fields from the plain JSON route.
  Per ADR-0039 and [log spec §§9.1–9.3](../../docs/spec/log.md), commit to
  `decision`, carry its pending or full receipt on replay via
  `replayed_receipt`, never a salt. Mark any difference in the committed view
  incomplete. Preserve a client's earlier pending commitment. Neither
  `$decide` nor CDS carries a body receipt. For `$decide` preserve
  `application/fhir+json`, deterministic UUIDs, the original GuidanceResponse,
  RequestGroup, Parameters, safe Task references and creation-event Provenance.
  Use an informational `OperationOutcome` for unavailable fields, as for missing
  Provenance, with consistent references. If no safe work item can be rendered,
  return a documented terminal OperationOutcome identifying the decision and
  omit executable suggestions. Keep FHIR errors on both FHIR routes.
* SMART must run `session_of`, including open-mode cookie resolution and
  `X-Mendari-Launch`, **before** a replay. Check current registration, level,
  expiry and replacement (ADR-0006). The opaque `ehr:` id identifies a user
  across launches. Bind the actual launch id, issuer, patient context and
  requested focus by commitment, never by raw session data. Maintain
  `refuse_links`, the first read's patient check and the EHR-401 logout.
  A replay after logout or loss of permission fails closed. A takeover that
  must read again checks a commitment to the effective input before repeating
  an upstream ask. A changed record requires reconciliation or a new request.

### A hook can make zero, one or many decisions

1. Verify the CDS principal, audience, fresh single-use JWT `jti`, origin,
   service and registered FHIR server on **every** attempt (ADR-0014). The
   transport must create a fresh assertion per attempt. A key never turns a
   used JWT into a credential. Apply `refuse_links` and local request validation
   before any fetch. Bind the authorized FHIR base separately from the
   operation fingerprint so another approved base cannot inherit a card.
2. An explicit header wins and uses the normal fingerprint and `422` rule.
   Otherwise derive a separately framed key from the scoped caller, service
   and valid `hookInstance`. Fingerprint hook, instance, canonical context and
   ordered draft-order identities, omitting refreshed `fhirAuthorization` and
   `prefetch`. No usable instance means today's unkeyed path. A **derived**
   fingerprint mismatch runs as unkeyed without displacing the first row
   (ADR-0037 §6). Distinguish a real mismatch from an unavailable store. Do
   not collapse missing instances, empty ids or duplicate orders into one key.
3. Share the real selection step with `invoke` (`focus_resources`, focus and
   site-code filters, first occurrence, order, maximum 50 or the smaller
   burst). Bind that plan by digest and ordinal, including positions for orders
   without ids. Count decisions, never cards. A zero-match success can commit
   an empty result without any decision. For one use the parent's id, with
   no part rows. For many pass `part_ids` to `reserve`, one generated UUID per
   ordinal. Keep both the ordered full set and the remaining set. A complete
   hit reads no EHR and charges no order. A derived hit can still cost a guard
   slot and a request rate unit. The daily CDS cap is in the route. Charge
   `charge` only for outstanding work, once before fetching, with the guard's
   first rate unit credited. Count every real upstream attempt separately.
4. Keep an active parent **reserved** while working. The part write must
   contend on the same parent row as takeover. Use a guarded parent UPDATE
   matching owner, generation, state, expiry and expected progress, with a
   predicate for the reserved part and its id. Update that exact child
   conditionally, enforce its count and gate the decision, related rows and
   events together. For the last part require every other part committed and
   commit the parent status too. A child-only update with a snapshot
   `EXISTS` on the parent can miss a concurrent takeover on Postgres. Do not
   add a second guard or a post-commit completion write. Read parent and parts
   consistently and reject missing, mixed or mismatched ordinals.

5. On a known interruption after progress, preserve the committed cards and
   the existing `200` warning for undecided orders. Mark the parent `partial`
   conditionally, never forget it. A crash leaves a lease to expire. Taking
   over `partial` or `released` changes it to **reserved** with a fresh owner
   and lease. The current implementation leaves it `partial`. In SQLite two
   immediate takeovers both succeeded, matching the assertion about state in
   `test_idempotency.py` but differing from `tests/sim/protocol_model.py`.
   A resumed claim stays with its owner until it yields or lapses.
   Use the recorded ids for the remainder. Prove that refreshed data matches
   previously attempted inputs before reusing their upstream keys. Never
   regenerate a committed decision to fill a gap, even after erasure.
6. Merge completed and newly completed parts in order. Honor the original
   card template, `show`, `also_show`, unreadable and refused cases, card UUID
   and `suggestion_id`. Use only currently authorized links. A missing renderer
   or unprovable reference yields a warning with no suggestion. A fully
   erased part makes a completed replay unavailable (`410`), never an empty
   success. Preserve the protocol's `cards` shape. Recheck erasure before
   resuming. Test 0, 1, 2 and 50 parts, header and derived keys, no instance,
   conflicting contexts, cap edge, abort and cut before/after each write.
   Include N→1, 1→N and N→fewer across expiry and simultaneous purge. Today
   `_read` ignores a lone part and `_parts_written` skips cleanup on an empty
   list. Delete obsolete parts on reuse and purge only the exact expired
   parents whose children were cleared. Do not independently select a second
   batch of parents.

### Two related writes already classified as natural

* `POST /cds-services/{service_id}/feedback` now combines natural observation
  identity with an optional supplied key. The service, organization, original
  requester and all 1–50 distinct cards are checked before accepting a batch.
  Match card, service, outcome and UTC instant. Compare only the suggestion
  ids and override codes for natural equality. A different code conflicts
  and refuses the batch. A different instant is a new observation. Comments,
  displays and extensions are never retained. The supplied key also binds
  the complete request. The answer counts accepted items, including repeats.

  At engine /5 a snapshot pages through the selected cards' histories, 128
  events at a time. The first identical event survives a legacy duplicate.
  Any disagreement refuses a new claim. The locked opening compares each
  card's latest sequence across all event kinds. A change repeats the read
  outside the lock, at most four passes under one five-second budget.
  The key holds ordered indexed predecessors and a digest of the event
  hashes. New events and any key commit in one write, including a key alone
  when every item already exists. A prior release still appends duplicates.
  Drain all older writers before relying on this guarantee. Long histories
  cost linear work, so keep the proposed indexed projection for a separately
  reviewed migration if measurements justify it.

  The maximum batch test on SQLite and PostgreSQL observed 365 parameters,
  24,975 parameter bytes and 106 returned rows. The keyed evaluation report
  with two measured provider types needed 44 parameters. Both sites retained
  one statement under the writer lock.
* `POST /api/notice/acknowledge` already chains once per person and version,
  even across organizations. The route returns true for a person even when
  the store returns false, and false for a non-person. Keep this natural rule.
  ADR-0037 §6 also promises I. A supplied key must reach the store even on
  the process-cache and already-acknowledged paths. Commit it alone on a
  successful no-op. Bind the acknowledged version and required flag. Never
  let an old resend acknowledge a newer notice or populate its cache. Test
  two organizations, two instances and a version change.

## Reviews, feedback, erasure and grades

These five use I. Keep the original validation and ownership checks. A new
key still expresses new intent and meets today's business rules.

| Method and template | Transaction | Rebuild | Test |
| --- | --- | --- | --- |
| `POST /api/review/{decision_id}` | 200, `_Review.resolve_review`. Update decision, note and all `review.resolved`, `output.resolved`, `action.resolved` events together. | Decision id, resolved time, final label, override, reviewer, allowed note, ordered verdicts and dispositions of that review only. Never a held text, new release or later proposal. | Race two keys for one pending review. Retry the winner after a later action. Each verdict and action resolves once. |
| `POST /api/audit/{decision_id}/outcome` | 200, `_Review.record_outcome`. Guard `observed_label` and that `outcome.recorded`. | From the exact event return id, final label and recorded-by. Never use the latest observed label. | A, then B, then retry A. B stays current. A pending review still refuses. |
| `POST /api/audit/{decision_id}/feedback` | 200, `_Feedback.record_feedback`. Insert the rating, supersede the prior one and keep the note and event together. | Original feedback UUID, time and `feedback.recorded` including `replaces`, expected answer and permitted note. | Retry a downvote after a correction, after note deletion and across reporters. Never supersede the correction. |
| `POST /api/audit/{decision_id}/erase` | 200, `_Retention.erase_input`. Guard input deletion, note clearing, the erasure group and a fact for the original `erased_at`. | Exact ordered note ids, input flag, actor, reason, time, decision id and `still_in_chain`. Tie to this group even for input-only or notes-only erasure. | Erase, create a later note, resend. The later note remains. Check the original decision's own replay separately. |
| `POST /api/written/labelling/{assignment_id}` | 200, `WrittenStore.record_grades`. Grade, end time, `written.graded` commitment and original `remaining` count in the audit store's write. | Only `LabelRecorded.remaining`, from the original opening count adjusted for the kept item. Authorize the same user, organization and labeller membership. | Retry after another grade, round close, membership removal and rejoin. No second grade, level, salt, text or current queue count. |

Use `test_held_text_routes.py`, `test_outcomes.py`, `test_feedback.py`,
`test_hosted_data.py`, `test_written_routes.py` and `test_written_leaks.py`.
Keep ADR-0025's blind grading and ADR-0027's by-name releases. The existing
pending check and per-reporter supersession give useful concurrency guarantees.
Neither locates the response to a particular network request.

## Governance, connections and evaluation

| Method and template | Plan | Atomic write and replay | Test |
| --- | --- | --- | --- |
| `POST /api/governance` | I 201 | `_Governance.approve_automation`. Guard approval insert and `governance.approved`. Rebuild original approval by id, including exact risk, digest, approver, reference and expiry. | Retry after expiry or revocation and with another approval active. No extension or new approval. |
| `DELETE /api/governance/{approval_id}` | I 204 | `revoke_approval`. Guard scoped live-row update and `governance.revoked`. Empty replay. | Same key after a competing revoke, versus a new key on an inactive row. |
| `POST /api/registry-approvals` | I 201 | `approve_registry_agent`. Guard live-digest check, insert and `registry_agent.approved`. Return the original id, registry, digest and creation fields. | Two keys cannot both approve a live digest. A resend after revoke and re-approval still names the first. |
| `DELETE /api/registry-approvals/{approval_id}` | I 204 | `revoke_registry_approval`. Scoped update and `registry_agent.revoked` together. Empty replay. | Re-approve the digest then replay the old revoke. The new approval remains in force. |
| `PUT /api/connections/{namespace}/{name}` | I 200 | `ConnectionStore.set`. Guard `agent_connections` upsert, optional origin grant and set event, or key alone for unchanged KEEP. Rebuild as set, with rules below. | Omitted token vs explicit null, origin grant race, changed endpoint and later clear. No token transfer or resealing. |
| `DELETE /api/connections/{namespace}/{name}` | I 204 | `ConnectionStore.clear`. Guard address, token and allowance removal and cleared event. Empty replay. | Reconnect and retry the old deletion. The replacement stays. |
| `POST /api/agents/{namespace}/{name}/evals` | R 200 | `agent_routes.run_eval` → `harness.keep` → `_Reports.save_report`. Guard report, ledger and `eval.recorded` with the reserved run id. Return the original scoped report and `_with_figures`. | Lose the report commit, change the benchmark and retry. Check original comparison, one report, case keys and exact usage. |

These approvals belong to the engine. Preserve risk eligibility, matching
registry origin and exact served digest, author separation, expiry, and stop
ordering (ADR-0002/0012/0016/0037). Never re-evaluate a historic grant against
the latest agent to build a response. Run `test_governance.py`,
`test_stops_moved.py`, `test_stop_order.py` and `test_agent_connections.py`.

The connection id survives replacement and clear. The event records origin,
token presence and actor. It omits the path and some timestamps. Capture
the small missing flags and times, plus the set-event reference. Return the
path only if the unchanged revision proves it and `shown` still permits it.
Otherwise omit it as `not_kept`. Never store the path for retries, open a token,
or repeat DNS admission on a hit. Preserve `may_allow`, the allowance recheck
under the lock, retired sealing-key check, and the difference between KEEP and
clear (ADR-0021/0022). Invalidate caches only following a winning change. A cut
after commit must leave caches able to refresh independently.

A synchronous evaluation currently draws its run UUID **after** `parallel_map`
in `build_evaluation`. Supply the reserved UUID up front. Enumerate cases in
dataset order and wrap the worker's call in a separate `upstream.scoped` with
a stable run-and-index scope. Keep repeats, checks, slots and draws distinct.
Do not share a mutable draw counter across workers. A cut run restarts as a
whole, never fabricates a partial report. Keep remote limits, patience, quota
and the no-comparison rule for registry benchmarks. Charge actual calls even
on a lost race, once per attempt including the cut-save fallback. Distinguish
a previous successful save by this attempt from a different claimant.
A service must deduplicate to guarantee one execution after a crash. A direct
model call can be paid twice. Preserve explicit paid-again refusals without
automatic retries (`test_busy_evaluations.py`, `test_cut_evaluations.py`,
`test_agent_provider.py`, `test_figures_are_runs.py`).

## The organization's agent store

Use `server/store_routes.py`, `core/agent_store.py::AgentStore` and
`evals/store_jobs.py::JobStore`. Preserve people-only access, authorization
to read corrections, exact digest semantics (ADR-0034), bounded execution,
detector and quota checks, separation of author and approver and store isolation
(ADR-0009/0016/0019). Never turn a digest conflict for a **different** key
into a replay. Status below is the first successful status.

| Method and template | Plan | Atomic write and replay | Test |
| --- | --- | --- | --- |
| `POST /api/store/agents/{namespace}/{name}/improvement` | P 201 | Reserve before `corrections_dataset`. Pin target, allowed ancestry, limit and source selection. Guard `add_dataset` and original skipped count. Return dataset metadata plus skipped. | Add corrections after success and retry. No reread, dataset, quota or changed count. Revoke read authority. |
| `POST /api/store/copies` | R 201 | Bind served source id, version and digest and renamed target before copying. Guard `admit` → `_insert`. Replay original draft detail and `copied_from`. | Change served source before retry and during takeover. |
| `POST /api/store/datasets` | R 201 | Guard `add_dataset`'s sealed dataset, usage and `store_dataset.created`. Pin version and content digest or upload identity. Replay original `_dataset_shown` by id. | Inline and multipart, cut before and after save, purge, rejection and busy cleanup. Never expose bytes. |
| `POST /api/store/jobs` | R 201 | Bind dataset, target and variants. Guard `JobStore.create`'s quota, `store_jobs` and `store_job.created`. Return creation's queued state, zero progress, original total and null terminal fields. | Advance to completion before resending create. No extra job or quota. |
| `POST /api/store/jobs/{job_id}/advance` | P 200 | Bind **one** step to this key at the job claim. Settle with the slice, or with its final report as described below. | Lose the nonfinal save, then call the next step from another tab, then retry the first. |
| `POST /api/store/keys` | I 201 | `add_key` guards author-key row and `store_key.added`. Return public key id, added-by/time and initial revocation state. | Hit the key limit and later revoke. Replay remains the initial metadata. |
| `DELETE /api/store/keys/{key_id}` | I 200 | `revoke_key` guards revocation time and `store_key.revoked`. Replay the id and original time. | A fresh removal of a revoked key still follows normal validation. |
| `POST /api/store/promotions` | I 201 | `promote` guards the new promotion, optional prior retirement, both version states and all events. Rebuild original `_promotion_shown` by id before later retirement. | Race promotions, replace the winner then resend. Keep report and author checks, no second retirement or cache change. |
| `POST /api/store/promotions/{promotion_id}/retire` | I 200 | `retire` guards that promotion's end, version state and event. Rebuild by promotion id and its retirement. | Re-promote the same digest under a new id. Old retry cannot stop it. |
| `POST /api/store/pulls` | P 201 | `hub_routes.pull_agent` → `fetch` → `admit_pulled` → `_insert`. Bind resolved version, signed digest, archive hash and registry. Replay the hub draft with recorded origin. | Change latest, race pins, replace a key, withdraw or fork. No network or pin write on replay. |
| `POST /api/store/uploads` | I 201 | `begin_upload` uses the **unchained** organization lock, stale cleanup, cap and new row. Guard the list there. Keep upload id, size, SHA-256 and creation time even after completion deletes the row. | Two callers for the last slot. Retry after cleanup, no recreated upload. |
| `POST /api/store/uploads/{upload_id}/complete` | P 201 | Reserve before assembly. Settle success in `checked_archive` → `_insert`, with the version. `finish_upload` is later housekeeping. | Cut on either side of deletion, including an invalid archive. Never lose the committed result to a missing upload. |
| `POST /api/store/versions` | R 201 | Fingerprint exact archive bytes, check size, trusted author signature and site-case rule. Guard `admit` → `_insert`. Return original draft detail. | Retry after withdrawal, race a file purge and a duplicate digest under a different key. |
| `DELETE /api/store/versions/{digest}` | I 200 | `withdraw` guards state, time and `store_version.withdrawn`. Return org, digest, withdrawn state and exact time. | Repeat after the draft-only gate no longer passes. |
| `POST /api/store/versions/{digest}/edits` | R 201 | Pin immutable parent and edit set. Preserve trained-path restrictions. Guard the child `_insert`. Replay child detail including parent digest. | Mutate parent state after save. Two keys must not create identical children. |
| `POST /api/store/versions/{digest}/tests` | P 200 | No saved report today. Reserve one run and finalize a bounded result as described below. | Drop after accepted proposals have been read. Verify counts, zero further calls or reads and denial after permission loss. |
| `POST /api/store/versions/{digest}/proposed-tests/{dataset_id}/{case_id}` | I 200 | `decide_proposal` guards the upsert with its exact accepted/dismissed event. Rebuild dataset, case, digest and original state from that event. | Accept, dismiss, replay acceptance. The latest state remains dismissed. Recheck `read_input` before answering. |

### Where the store crosses transactions

* **Admission.** Share one version replay across upload, completion, copy, edit
  and pull. Allocate the version id before the first try and thread it through
  `admit` and the file-loss retry. Keep `_keep_files` content-addressed and
  unchained. Recheck parent, digest, file presence and quota in the existing
  opening. Commit the guarded version, usage and `store_version.created`
  together. Rebuild `_detail` from immutable metadata with initial draft state
  and creation time, never file bodies. Use the same constructor for the first
  answer. Remove reliance on a later read of mutable state for jobs, datasets
  and promotions too. Recheck the cached author trust against revocation at
  admission if the signature check happened before the reservation's final
  write. Keep byte-quota concurrency limits as documented.
* **Uploads.** Creation and each part now commit their key with the existing
  unchained write. A keyed part binds the exact bytes. An unkeyed part can
  still replace an earlier value. A delayed keyed retry returns its original
  total even after replacement, another part, completion or cleanup. The
  receipt commits to the upload id, result fields, writer and request. It
  contains no part body. The direct and transaction-pooled Postgres tests
  cover missing write counts. A Chromium trial dropped the start and both
  part replies and verified one new key per step and identical retry bytes.

  For finalization bind the verified size and digest, and
  claim consumption **by upload** as well as by caller key, so a second key or
  another dataset request cannot consume the same upload concurrently. Use
  an expiring owner on the upload under the existing parent lock. Exclude part
  changes while held. In the final chained opening take the owned row
  `NOWAIT`, verify the lease and owner, mark it consumed with the guarded
  result, then remove bytes outside the lock. Reclaim abandoned leases, never
  consumed uploads. Keep today's quota-before-join and busy-leaves-parts rules.
  A terminal rejection that consumes an upload needs a durable, sanitized
  refusal code committed with consumption before deletion. No raw report,
  filename, body or subsequent attempt at admission. A missing upload alone
  proves no success. Exercise rejection and stale cleanup racing completion.
* **Pull.** Resolve an unversioned reference once, fencing the resolution before
  pin changes. Resume against that exact subject. Keep `OrgPins`' organization
  lock and compare-and-set, pinned signer and log introductions, consistency,
  age, recalls and sticky fork checks. A pin records verified history even if
  admission fails. Never roll it back or take `accept_new_key` as permission
  for a different key on retry. Revalidate authorization to change a pin and
  ownership at its write. Only the version commit completes the pull. Never
  call a historical draft a current safety clearance.
* **Improvement and tests.** `corrections_dataset` reads inputs. The test route
  runs `run_behaviour_tests` and, with permission, `proposed_results`. The
  latter chains each read, even on a cut. Neither a read event nor the version
  digest proves that a run finished. Freeze the ordered case selection and
  provider configuration by commitment. Use stable run-and-index upstream
  scopes. Check current permission and erasure before resuming. If the snapshot
  cannot be reconstructed, stop with an explicit conflict. Keep preparatory
  reads auditable on every actual access, including a retry that genuinely
  reads again after a crash. A committed replay reads no cases.
  For tests only, add a short-lived typed result containing run id, digest,
  aggregate pass/fail counts and whether proposed tests ran. Guard its insert
  and completion together in an unchained transaction after the run passes
  its cut checks and required reads are chained. Return those counts on replay
  with case arrays `not_kept`. Never retain descriptions, failures, expected
  labels, inputs or an improvement case list for replay. A caller requesting a
  new measurement chooses a new key. This is the smallest result worth keeping
  for a potentially paid run.

### One advance must mean one step

`JobStore.advance` already serializes a job, claims with an expiry, rejects stale
saves, reuses `eval:<job>:<case>` upstream scopes and finishes a report only
once. `SLICE_SECONDS` (20) limits starting more cases. The claim covers
`SLICE_REQUEST_S` (290) with no renewal. None of this prevents the next slice
from running after the previous response was lost.

1. Reserve the request. In the existing unchained `_locked` transaction record
   its operation id, job id, starting `done`, current job claim, target,
   dataset digest and consent to `pay_again`. Commit this binding and job
   claim together under the request guard before model work. An existing
   terminal job, a held job or a deliberately short no-op gets its own
   committed observation including original counts and wait values. A later
   poll or next slice uses a **new** key. A retried identical key never becomes
   a future poll.
2. At `_keep`, compare job claim and starting offset under the job lock as
   well as request ownership in the guard. Commit lines, header, latencies,
   end offset, pause or claim release and the step facts together. Record usage
   of work actually performed even for a loser. Keep the required separate
   input-read audit. A displaced claimant must not advance from a newer offset.
   On resume, bind the same step only if still eligible, otherwise settle
   its saved facts or report lost ownership, never take another slice.
3. For a nonfinal save commit the request here, including the actual status
   and fixed facts for `turned`, `short_s`, `lost` or a refusal after progress.
   Preserve `JobWaiting`, `JobCaseUnfinished`, daily limits, `paid_again` and
   no-retry pauses. Bind a paid refusal with its pause at `_keep` or
   `_release`. Never let an old `pay_again` consent authorize a later pause.
   A refused no-work attempt that legitimately invites a retry may release.
4. At the last save record **report only** with the job's completed offsets.
   Retry only `_report`. Guard `_finish`'s existing NOWAIT transaction over
   `_insert_report`, ledger, `eval.recorded`, job terminal state, report id
   and request completion. If another authorized caller finished it, attach
   this step to the one existing report. Bind `_fail` similarly in its
   unchained transaction, retaining the job's own claim checks. On replay use
   the step's original fields, even if `_finish` cleared the lines.

Current-mark implementation detail. The first job transaction prefixes the
claim before any decision, for both forms of advance. A provider can report
usage for the first time in a returned result or partial meter. Waiting to
protect such a claim until a second transaction would allow expiry to repeat
that work if the protection and pause both failed. The marker uses the same
row, statement and lease. When an unkeyed claim loses its update count,
no case starts. A locked comparison releases only that exact claim and
restores an earlier pause when present. An interrupted local decision with
no sends can retry after a confirmed release. A crash before that release
can conservatively require consent, including for a local job. Old writers
do not enforce this marker and must drain before relying on the guarantee.

Run `test_store_uploads.py`, `test_store_rows.py`, `test_store_promotion.py`,
`test_store_improvement.py`, `test_hub_routes.py`, `test_registry_pull_log.py`,
`test_store_jobs.py`, `test_job_claim.py`, `test_job_held.py`, `test_job_steps.py`
and `test_retry_after_kept_nothing.py`. Force cuts around claim, reads, save,
release, failure and report. Include simultaneous keyed and unkeyed callers.

## Accounts

Use `server/auth.py`, `server/backend_services.py`, `_Accounts` and `_Machines`
in `core/audit/`. Authorize current people and roles on every replay, including
the selected organization pin, grantable roles and review-organization restriction.
Preserve the last administrator and a pending member's invitation revocations.
The last three operations need SMART Backend Services enabled. They are
administrator writes, separate from the OAuth grant.

| Method and template | Plan | Atomic write and replay | Test |
| --- | --- | --- | --- |
| `POST /api/auth/access-requests` | P 202 | `request_access`. Guard optional user, request and events together. Bind every successful-looking no-op too. Always return the same requested/org acknowledgement. | Absent organization, already joined, already open and over-cap are indistinguishable. Retry after the request closes. |
| `POST /api/auth/access-requests/{request_id}` | I 200 | `handle_access_request`. Guard handled request, optional membership and related events. Return id, original outcome and creation membership or null. | Grant versus refusal in parallel. Retry after roles change. |
| `POST /api/auth/invitations` | I 201 | `create_invitation`. Guard invitation and event. Read original safe invitation fields and initial status by id. Mark `link` shown once. | Lose the link, consume or revoke it, retry. One invitation and no token. |
| `POST /api/auth/invitations/accept` | P 200 | `accept_invitation`. Guard invitation use, optional user, membership, closure of requests and all events. Replay membership's original organization and roles, with the session rule below. | Lose the answer before and after selection. Try another user, another launch of the browser and a removed membership. |
| `DELETE /api/auth/invitations/{invitation_id}` | I 204 | `revoke_invitation`. Guard only the scoped open invitation and revocation event. Empty replay. | Race acceptance, replay only the winner. |
| `POST /api/auth/keys` | I 201 | `create_api_key` and `_insert_key` guard the hashed credential and `key.created`. Rebuild original metadata, scopes and preset from the event. `key` shown once. | Retry after rotation and revocation. One creation, no credential or hash. |
| `POST /api/auth/keys/{key_id}/rotate` | I 201 | `rotate_api_key` guards successor, predecessor expiry and replacement link, `key.created` and `key.rotated`. Return successor metadata, original `replaces.id` and overlap expiry. `key` shown once. | Concurrent rotations, zero overlap, then another rotation. One successor per original. |
| `DELETE /api/auth/keys/{key_id}` | I 204 | `revoke_api_key` guards revocation and event. Empty replay. | Reissue by name under a different id and retry the old revoke. |
| `DELETE /api/auth/members/{membership_id}` | I 204 | `remove_membership` guards member end, pending invitation revocations and all events. Empty replay. | Concurrent removals of administrators, pending member and later rejoin. |
| `PUT /api/auth/members/{membership_id}/roles` | I 200 | `set_membership_roles` guards role change and `membership.roles_changed`. Use that change's roles and original identity fields, withholding mutable personal fields if no longer provable. | Change twice, replay the first. Check last-admin protection and current caller rights. |
| `POST /api/auth/clients` | I 201 | `register_client` guards OAuth client and `client.registered`. Rebuild initial role, scope, key summaries and id. Return the public token endpoint only if unchanged. | Replace the key set, then retry registration. No new identity or key material. |
| `POST /api/auth/clients/{client_id}/keys` | I 200 | `replace_client_keys` guards compare-and-set of `keys_version`, token deletions and `client.keys_replaced`. Return that event's summaries, time and dropped count. | Issue against old keys during replacement and against new keys before replay. No second invalidation. |
| `DELETE /api/auth/clients/{client_id}` | I 204 | `revoke_client` guards revocation, token deletion and event. Keep the NOWAIT token reads on both client changes. Empty replay. | Concurrent token issuance, repeated deletion and organization isolation. |

For the two person-only routes, authenticate `member_session` **before** the
lookup. Do not use `principal.org or DEFAULT_ORG`. Use a domain-separated
person-only key space (an invalid organization sentinel reserved to this table,
never passed to tenancy), stable across membership selection. Bind the submitted
target in the fingerprint and validate the affected organization from the
accepted record. Never widen an organization-scoped query. For access requests
keep the current fast refusals outside the global lock. Reserve before the
existence check, finish a genuine creation in its one write and a masked or
already-open response with the same key-only acknowledgement. Normalize status,
body, replay headers and retry behavior in all paths. A retry after a refusal
must not create a new request just because the organization now exists.

For acceptance bind the token by fingerprint only, then verify the invitation's
accepted user, verified address, membership id and organization on replay.
`select` calls `smart_replace` **after** durable acceptance, only for the original
session that had no organization. Never run selection on resend, set a cookie,
extend a session or switch a later tab. Report `selected` as unavailable
(`not_kept`) on replay. Read `/api/auth/me` for current selection. Loss of
membership or address authority discloses nothing. Revoking a lost key or
invitation requires its id only.

Run `test_accounts_store.py`, `test_auth.py`, `test_memberships.py`,
`test_two_organizations_memberships.py`, `test_backend_services.py` and
`test_administrative_audit.py`. Keep ADR-0004/0008 and ADR-0015's role rules.

## Registry administration

All 13 are I in the **registry** transaction. Engine sign-in supplies the
person. Give `RegistryStore` an `IdempotencyKeys` over its own backend and
`REGISTRY_TABLES` (`hub_idempotency`, `hub_idempotency_parts`). Pass a store
resolver to the guard and middleware, since the registry is constructed later
in `server/app.py`. The engine and registry may share a physical database.
Do not write an engine receipt for a registry transaction. Resolve the key
within the target API's store and enforce conflicts across routes there.

Factor the current `person`, `held`, `reviewer`, `not_theirs` and site checks
from `server/registry_routes.py` for replay. Verify the reviewer role in the
configured review organization, scope the key to that acting organization,
and verify target ownership and separation independently. Never make a
pending namespace public. Bind a version by namespace, name, exact version,
digest and archive hash. Preserve ADR-0012/0015/0017 visibility and ADR-0039's
public statement order. Guard both registry rows and every staged private
and public event.

| Method and template | Commit in `hub/registry.py` or `hub/sites.py` | Rebuild | Test |
| --- | --- | --- | --- |
| `POST /api/registry/namespaces` | 201, `claim`. Namespace, pending claim and both events. | Initial holder view, community type, unlisted, no keys, no later note. | Add keys and approve before replay. Preserve pending cap. |
| `POST /api/registry/namespaces/{namespace}/keys` | 201, `add_key`. Key row and event, or key-only success for same owner. | Namespace and public key id. | Repeat after the cap, conflict with a site key or another owner. |
| `POST /api/registry/review/agents/{namespace}/{name}/{version}` | 201, `review`. Review id, ordinal, row and event. | That review's `_with_review` view, checked and claimed fields separated. | Newer review then replay older, preserving latest ordinal. |
| `POST /api/registry/review/agents/{namespace}/{name}/{version}/delete` | 200, `delete`. Tombstone, archive cleanup when unshared, private event and required public withdrawal. | Original deletion reason/time and safe version metadata. No archive or deleted content. | Delete an already recalled version. Preserve one public withdrawal and other references to shared bytes. |
| `POST /api/registry/review/agents/{namespace}/{name}/{version}/recall` | 201, `recall_as_registry` → `recall`. Signed yank, event and any public withdrawal. | Stored yank and original review view, no new signing. | Rotate the signer, delete, then resend. No second withdrawal. |
| `POST /api/registry/review/namespaces/{namespace}` | 200, `decide_claim`. Claim, decision event, all `_issue` statements and applicable countersignatures. | Original decided claim, note and decision time. | Approval with pending versions and withdrawals, simultaneous refusal, immutable first answer. |
| `POST /api/registry/review/namespaces/{namespace}/publisher-type` | 200, `set_publisher_type`. Move the same-value shortcut into the opening for keyed requests. | Namespace and type at this change. A no-op writes the key alone. | Change type after a successful no-op and resend. |
| `POST /api/registry/review/sites/{site_id}` | 200, `decide_site`. Guard pending-site transition and verification/refusal event. | Restricted decision fields as of the event. | Reject both own site and own organization. Replay after closure. |
| `POST /api/registry/sites` | 201, `register_site`. Site creation and event with cap check. | Original pending `_site_shown` with no keys. | Later key and verification cannot change this result. |
| `POST /api/registry/sites/{site_id}/keys` | 201, `add_site_key`. Proof, active site and key-role checks, insert and event. | Site view at addition, key ids and dates only. | Revoke then retry. No second registration or proof exposure. |
| `DELETE /api/registry/sites/{site_id}/keys/{key_id}` | 200, `revoke_site_key`. Check the path's site-key pairing, guard revocation, compromise flag and event. | Site view at revocation with the original key state. | Add another key then retry. Wrong site, owner or changed compromise flag cannot reuse the result. |
| `POST /api/registry/tokens` | 201, `mint_token`. Limit checks, token hash row and `token.issued`. | Issuance metadata, initial use/revocation fields null, `token` shown once. | Use, revoke, retry, at the daily and live caps. No second token. |
| `DELETE /api/registry/tokens/{token_id}` | 204, `revoke_token`. Guard first revocation and event, or key alone when already revoked. | Empty. No post-commit token-list read needed. | Revoke during publication and replay after revocation. |

Return a projection fixed by the winning transaction on the first request as
well as retries. In particular replace `claim`'s subsequent lookup and avoid
assembling a site from an unbounded later read. For site changes capture the
event boundary and project the site transitions up to it, including precisely
the keys added or revoked by then. For a version retain the exact review id,
listing/acceptance and withdrawal references used by the first view. Compute
mutable display fields only from those references. Withhold any unprovable
field. A tombstone, loss of access or disclosure restriction takes precedence.
No history view re-publishes content, changes the current recall set or vouches
for a version today. Test `test_registry_mount.py`, `test_registry_review.py`,
`test_registry_claims.py`, `test_registry_site_accounts.py`, `test_registry_tokens.py`,
`test_registry_rows.py`, `test_registry_log.py` and `test_registry_chain.py`.

### The seven registry protocol operations

These are separate from the 13 above. Implement natural equality **inside**
the registry app and store for both mounts. The engine guard considers this
mount public and `_route_of` does not descend through a Mount. Preserve
`require_publisher` or ticket-secret verification before reading bytes, route
body caps, per-address limits, signature, allowed skew, current authority
and locked `_still_owned` or signer rechecks. Refuse revoked keys and never
disclose pending material. Use the publisher token's verified organization
and `token:<id>`, or the verified site's organization, site, signer and
ticket as applicable. No bearer secrets in scope. For a supported header use
the registry's key tables after authentication with the same derivation on
every instance of that registry. Keep standalone operation independent of
engine settings. Document the ADR-0037 no-hash-key fallback for installations
without an input hash key. Never silently share a database between instances
with different key derivations.

| Protocol operation, relative to `/v1` | What holds now and what to finish |
| --- | --- |
| `PUT /agents/{namespace}/{name}/{version}` | `RegistryStore.publish` refuses an existing version before verification. Match exact archive SHA-256 **and** signed agent digest, subject and authorized publisher. Identical publication returns its original safe `201` projection. Other bytes stay immutable-conflict `409`. Honor a header via R before regression, guard version, private record, any public statement and countersignature together. Preserve pre-staging, purge and refusal cleanup. Resolve concurrent identical publication at the opening too. Never resurrect withdrawn content. |
| `POST /namespaces/{namespace}/keys` | A publisher sends a public PEM. The key id supplies natural identity. `add_key` already returns the same key id for the same owner. Keep principal, namespace, normalized public-key identity, role and revocation checks. No second `key.added`. |
| `POST /agents/{namespace}/{name}/{version}/evaluations` | `publish_evaluation` already recognizes a live canonical signed record by `evaluation_id`. Resolve the concurrent `sent` branch by the same rule. Preserve ADR-0020 supersession, configuration, dataset, time and signing checks. A superseded result must never become live or claim to be live again. |
| `POST /agents/{namespace}/{name}/{version}/yank` | In `recall` compare the validated signed fields and signature with the stored `hub_yanks` record for that exact subject. Rebuild a matching historical result. A different record still conflicts. No extra withdrawal, including a race with a registry recall or deletion. |
| `POST /agents/{namespace}/{name}/{version}/reports` | `accept_submission` authenticates by the ticket's submission secret and verifies a signed record. An exact already-reported ticket may return a read-only acknowledgement by ticket, site, signer and canonical full body hash after authentication. Do this before the open-ticket predicate would reject it, including under lock. Keep nonce, report, ticket update, correction linkage and both events atomic. A changed record never counts twice. |
| `POST /tickets` | `site_signer` rejects a spent nonce before charging the site. `request_ticket` deliberately spends it in a **first** commit before version checks. A second commit issues the ticket, possible correction and one-time `submit_secret` whose hash alone survives. Keep the consumption and the client's `_ONCE` exception. Use the reconciliation procedure below. |
| `POST /tickets/{ticket_id}/withdraw` | `withdraw_ticket` spends the nonce with the scoped transition and event. Retain a bounded equality proof for this signed withdrawal and ticket in the same transaction. Answer the exact authenticated repeat with the withdrawal metadata only. Another use of the nonce remains `409`. |

Use a domain-separated digest of the canonical **whole signed record**, including
format and signature, for equality. A nonce alone proves consumption only.
For site operations compare the same site/nonce across formats, and verify
the original method, subject, key and ticket. Keep the existing unique nonce
constraint and twice-skew cleanup. Do not give a recorded duplicate a fresh
time window or debit the site's key bucket. Preserve legacy refusals when
there is no trustworthy equality proof. Return only an acknowledgement that
this submission was already recorded, never accept it again as new evidence
(ADR-0017 §7). Preserve the refusal of stale, invalid, changed or differently
scoped requests.

For ticket issue, the state after a lost reply may be **spent without a
ticket**. Bind a request digest at nonce spend and the ticket id only at
issuance. Keep the two distinct outcomes. For an exact, authenticated
retry where policy permits, give the existing ticket id and safe metadata
with `submit_secret` marked `shown_once`. A consumed nonce without issuance
is a terminal conflict. Never create another ticket automatically or release
a nonce on a failed validation. Look up the site's outstanding ticket, withdraw
an unusable one with a fresh signed record, and request a new one deliberately.
Keep `RegistryClient._json`'s warning about a lost answer for older servers
and irresolvable cases. Separate this protocol from an engine user's ordinary
retry.

Add mounted and standalone dropped-answer tests to `test_hub_client.py`,
`test_registry_regression.py`, `test_registry_yank.py`,
`test_publisher_evaluations.py`, `test_site_tickets.py` and
`test_site_reports.py`. Split tests that currently demand blanket `409`
into exact-match acknowledgements, changed-record conflicts and auth
refusals. Preserve the rate, skew, secret, unlisting and correction cases.

## Keep the exceptions precise

The remaining inventory does not need a blanket key wrapper. Test each twice
and amend inaccurate reasons in `ROUTES` when implementing the contract.

| Operations | Expected behavior on a second call |
| --- | --- |
| Four POST FHIR `_search` operations (AuditEvent, CodeSystem, Provenance, Task) and the six GETs in `READS_THAT_CHAIN` | Reads. Count a real reader's second `input.read` where applicable. No synthetic replay of the original disclosure. |
| GET agent detail and FHIR metadata | Natural first-sight deployment and capability version records. Verify one registration for the same identity, including two callers. |
| POST connection check | Intentionally probe the service again with a new check scope. No decision or stored probe result. |
| POST system audit verify, alerts test and EHR check | Fresh probes. Verification updates `system_runs` and can alert on a broken chain. The test posts once and records an `alert_deliveries` row. The EHR check reads public configuration and records the last run. A second deliberate test can post again. A lost webhook response needs delivery reconciliation. No automatic keyed retry. |
| POST organization selection, logout and SMART logout | Set or end the caller's own session. Preserve authentication, expiry and revocation. Never replay a cookie or a previous organization selection. |
| POST OAuth token and GET login, callback, SMART launch and callback | Protocol-managed, with one-use state or assertions and fresh short-lived credentials. Never use an old success to renew access. |
| Internal backup report, checkpoint, retention, monitor, log and log export | Keep cron authentication and mark checks. Backup reports update last-run status. The checkpoint has date identity. Retention removes remaining data and can append another purge summary. Monitoring resumes daily organization claims and retries due deliveries. Log turns integrate each event once, and export streams from the supplied head to the newest eligible head. A later run may advance or alert. Verify these exact bounds, including failure paths. |

For probes with external or paid effects, explicitly reject a header before
work instead of letting a generic caller infer protection. Keep compatibility
for plain reads and existing protocol callers. No automatic retry in a client
based solely on the presence of a header on an unsupported route.

## Proposed clarification to ADR-0037

Record these deltas for review before enabling the affected routes. They
are proposed here only. The original clauses otherwise stand, including
the one-day horizon, optional keys and the distinction between one committed
effect and repeated paid calls.

1. **§2.2 and §6, scope.** The engine and registry are distinct key spaces,
   even when mounted together. Within each, reuse across method or template
   conflicts. Give only the two person-only joining routes their separately
   framed scope, and bind SMART to the actual launch. Keep all registry
   protocol checks before lookup. No change to which principals may act.
2. **§2.5, owning a part.** A yielded `partial` row is immediately resumable.
   Once taken it has an exclusive live reservation, as the model assumes.
   Fence on the owner token and generation. A key for an advance identifies
   one step. A report-only continuation never advances another slice.
3. **§2.7 and §6, honest answers.** A keyed ask returns the judgment of
   that ask. A historic replay conveys no new authority. Preserve successful
   status and every safe, provable field. Ordinary JSON carries the replay
   object. FHIR resources and CDS cards keep the standard body and convey
   incompleteness through OperationOutcome issues or a non-actionable warning,
   plus the replay header. A proposed work item that cannot be represented
   safely fails closed. Session selection and unretained test detail are
   unavailable. Store only typed, expiring facts when immutable records are
   insufficient. No new retention of case content or secrets.
4. **§6, natural operations.** Honor headers in addition to natural identity
   for CDS feedback, notice, part PUT and archive publication. Other signed
   records use their own authenticated identity. An exact duplicate can
   acknowledge an earlier commit within the protocol's authority and validity
   window. A nonce never grants another effect. A one-use ticket secret
   cannot be returned twice. A spent nonce may represent a refusal. Preserve
   stricter signature, revocation and supersession rules. Describe the system
   probes' real bookkeeping and intentional repeat behavior explicitly.
5. **§7, retries.** Use a fresh credential proof per attempt where required.
   An overall deadline must cover the route's own bound and recovery, with
   limits for work that previously had only per-case bounds. Never retry a
   terminal paid-work refusal or an unsupported external effect. The overload
   exception for known API keys follows ADR-0038 and the current load tests.

Agree these boundaries explicitly. Until an affected route has a tested
contract keep it pending, or retain its stricter existing natural refusal.
No plan item can be closed merely by changing a reason string.

## Deliver and verify in this order

1. **Evidence and existing keys.** First commit failing cases for the action
   judgment, busy hold, receipt no-op, missed key followed by a state refusal,
   owner replacement, partial takeover and dual feedback submission. Expand
   the inventory and track the **exact** remaining set. Keep current caller
   behavior until a route's contract passes. Fix the action and ownership
   cases before any wider rollout. If changing the stored action format,
   coordinate the writer fence described below.
2. **Common write and replay.** Prove one engine write with a mutable result
   (`record_outcome`), one no-op and one scoped registry write. Exercise
   both databases and the pooler before converting siblings. Ship the other
   I routes in small groups with their own failing tests first. Keep the
   authorization, data selection and representation logic in each family.
3. **One reserved effect.** Complete JSON FHIR, SMART and the FHIR operation,
   then evaluation, version and dataset admission and job creation. Run the
   real guard, validators and clients. Prove no fetch or paid work on a
   committed hit. Carry CDS feedback and notice independently.
4. **Protocols.** First prove multipart ownership against the model. Then
   enable CDS, advance, upload consumption, correction reads, tests, pulls,
   joining and registry protocol operations as their individual tests pass.
   Do not wait until integration to test cut commits at each boundary.
5. **Closure.** In every batch update the client, the public contract,
   examples, refusal and retry instructions, and the route-specific evidence.
   At zero pending, remove the placeholder policy, tighten the machine checks
   and update the engineering standard's row 2, build log and task status.
   Keep the stop-order evidence intact. Follow the program's independent
   reviews, CI and authorized release verification separately.

### Client and wire contract

* Extend `client/_client.py::OPERATIONS` and the public calls alongside each
  enabled operation. Keep one `Retrying` policy and the stand-alone import
  contract, including `log_format`. Add a narrow authenticated transport for
  a person's existing session, launch pin, organization pin, bearer key or
  fresh per-attempt assertion as appropriate. An API key alone cannot exercise
  a people-only route. Support raw bytes, query and required headers, FHIR
  content types, nested decision ids for `_kept_pending`, return of empty
  bodies and partial/secret metadata. Avoid automatically retrying an
  unrepeatable stream. Enforce reply size and time limits on each attempt,
  including a cut during the body read, beyond receipt of the headers.
* Allocate a UUID per logical action and reuse it across attempts, changing
  credentials only as their protocol requires. Honor bounded jitter, transport
  loss and `429`/`503` or in-progress `409` with valid `Retry-After` within
  the overall deadline. No loop on terminal conflict, validation, authorization,
  gone material or paid refusals. No fallback to an unkeyed write after an
  old server's `400`. A new step, a new measurement or a deliberate fresh
  authorization gets a new key. Preserve the release client's downgrade
  refusal and bounded fresh ask. An old replay never by itself authorizes a
  call to the runner, including with signing off.
* Update `hub/client.py`, `sandbox/fhir_workflow.py`, `sandbox/smart_launch.py`,
  `sandbox/cds_client.py` and `sandbox/pilot_check.py` where they issue these
  writes. Update the dashboard's retrying paths, in particular job polling,
  distinguishing a transport retry from advancing again. Keep the independent
  EHR Communication claim. A Task posted by the sandbox or an external runner
  needs target deduplication by decision identifier or reconciliation after
  a cut. Never forward the engine key as a credential or a promise that a
  downstream system has deduplicated. A runner still needs `effect_key` and
  reconciliation of a start without a receipt.
* Describe headers, error bodies, replay schemas and original statuses per
  operation in `server/api_docs.py` and the route models. Preserve strict
  models such as `LabelRecorded` with a separate replay schema. For registered
  CDS origins update `server/cors.py` to allow `Idempotency-Key` and expose
  `Idempotent-Replayed` with `Retry-After`. Keep origin, cookie and audience
  restrictions. Document version support, horizon, rotation, loss of
  one-time values, incomplete Tasks, derived keys and changed conflicts in
  `docs/guides/api.md`, the authoring guide, threat model, effects inventory,
  incident runbook and changelog.

### Gates for each operation

* Use the synthetic contract recipes and the actual app, with any missing
  recipes added. Compare the union of declared keyed operations, builders,
  client operations and tests **for equality**, counting hybrid policies.
  Replace the six-operation path substitution in `test_client_contract.py`
  with template matching. Include Backend Services, pulls, both registry
  forms, SMART sessions, two organizations, changed roles and no organization.
  Exercise external shapes with `test_openapi_contract.py`,
  `test_fhir_routes.py`, `test_smart_launch.py`, `test_cds_auth.py`,
  `test_cds_cors.py`, `test_cds_hooks.py` and `test_cds_feedback.py`.
* For every keyed operation run no header, malformed and conflicting headers,
  two identical submissions, same key with changed request including path
  and method, two keys with the same body, simultaneous owners, forced stale
  guard lookup and a request after a later mutation. Drop before dispatch,
  after the first answer and mid-body. Cut before and after **the selected
  effect commit**, separate from authentication, reservation, prep and
  cleanup. Force busy store, lease expiry, cancellation, takeover and restart.
  Count committed business rows, exact event groups, usage, unique upstream
  keys and external attempts. Compare status, media type, safe headers, fields
  and documented omissions, then verify both chains and the log statements.
* Keep the existing replay matrix, telemetry canary and log answer, receipt,
  erasure and client tests. Add sensitive sentinels in every new field. Scan
  key and detail rows, diagnostics, logs, traces and errors. Test current and
  former PHI modes, retention, rotations and invalid references. Check both
  receipt paths and the absence of a new salt, secret or release token.
  Run the simulator and `test_protocol_model.py` on real takeover, part and
  ownership traces. The existing chain-only check cannot observe an unchained
  reservation. Capture test-only transition ids at fail points without adding
  key data to production events.
* Keep `test_one_assignment_through_two_instances`, planted faults, stop
  ordering, tokens on/off and the CI `retries` job (10,000 SQLite with three
  kills, 2,000 Postgres with two). Require zero duplicate committed effects,
  zero prohibited writes past stops, expected recoveries and no model
  refusals. Report recovery times and CI minutes. Extend coverage to a
  partial hook, a job step and a registry write. Keep the demo at 326/600.

### Upgrade, cost and rollback

* A helper or a replay backed solely by existing immutable fields can stay at
  the current mark if the pin and mixed-writer tests prove compatibility.
  This **full** design requires new durable facts. Plan one coordinated
  engine raise from `mendari-engine/5` to `/6` for the needed facts, indexes,
  input commitments, feedback identity, upload ownership and step progress.
  For the registry start from the checkout's `mendari-registry/4`. A change
  confined to existing `hub_idempotency` references needs no DDL. Raise to
  `/5` for new registry facts or nonce equality proofs. Check the marks again
  when integrating. `v0.5.0` actually shipped engine `/5` and registry **`/3`**.
  Test real `/3` upgrades as well as already-opened `/4` databases. Never
  edit a released pin, recycle a deployed mark or assume both stores move
  together.
* Use each store's `_migrate`, schema, indexes and named migration step.
  Backfill derived identities from validated events only, in deterministic
  bounded batches. Exercise empty, old and partially populated tables,
  interrupted migration and rerun. Preserve old key rows, expiry, ids and
  claim tokens. Decode legacy shapes explicitly, fail closed when evidence
  is insufficient and do not repeat a committed write. Preserve prior chain
  bytes and E5's log origin, bridge, signatures and heads. Run the original
  registry `AfterDDL` attestations only when crossing from before `/4`.
  Do not create a second bridge or repeat public attestations.
* ADR-0028 fences **chained inserts**. It cannot alone fence an old process's
  unchained reservation, purge, job save or upload. Drain old writers and
  quiesce queued retries before migrating. For incompatible unchained changes
  add database-checked writer versions on affected transitions or stage a
  compatible release that takes the shared protocol first, as E3 did. Test
  actual overlap, including a paused old claimant and a key-only no-op.
  New code on an unmigrated store writes nothing. Test `NotMigrated`,
  `WriterFenced`, readiness, refusal after restart and rollback by restoring
  the verified pre-upgrade backup with its matching binaries. Reconcile
  post-backup actions, revocations, erasures and requests whose keys could
  be missing before reopening traffic.
* Extend `tests/support/writer_pin.py` for any stored documents and closed
  vocabularies. Generate new pins only on the full run. Use
  `test_writer_pin.py`, `test_log_migration.py`, `test_registry_migration.py`,
  `test_older_releases.py`, `test_older_registry.py`, `test_restore.py` and
  the site's upgrade tests. Keep the real release matrix through the last
  shipped version. Include a current-to-current restart during a live lease
  and a cut across the named migration on both databases.
* Re-run the existing direct and transaction-pooled tests for fresh snapshots,
  fencing, stop order and cut commits. Update `test_lock_tables.py` including
  dynamic guards, parts, registry tables and new mixed-use tables. Keep its
  checks on unchained uploads unless a measured design explicitly adds a
  NOWAIT opening as above. Hold `lock_ratchet`, shapes, bytes, round trips,
  reader and counter isolation, capacity and load on Postgres. Report new and
  replayed route costs separately, including zero-work no-ops. Measure a
  keyed and unkeyed `scripts/bench_chain.py` scenario (add the missing keyed
  path) on a quiet machine, SQLite and Postgres direct and pooled at 0, 1 and
  5 ms. Report throughput, p50, statement counts, lock time, key storage
  per request and purge cost. Explain each baseline change from a run.
  The keyed path is `--keyed` (2026-12-15). It measures each setting again on a
  database and servers of its own, a fresh UUID key on every decision, and writes
  `keyed` beside the unkeyed figures, which it leaves as they were:

  ```sh
  # SQLite alone, then Postgres direct and pooled at 0, 1 and 5 ms (CLAUDE.md has
  # the two containers). Replays are timed apart and must add no provider call.
  uv run python scripts/bench_chain.py --database-url '' --sqlite --keyed --runs 5 --json keyed-sqlite.json
  uv run python scripts/bench_chain.py --keyed --replays 20 --runs 5 --json keyed-postgres.json
  ```

  `keyed` holds decisions a second, p50 and p95, a decision's round trips and its
  statements under the lock, the lock's hold and wait, the key rows and bytes a
  request, one whole purge batch and the replays. `--check` reads it only where a
  baseline has it, and neither kept baseline does. `tests/test_bench_chain_keyed.py`
  runs it small on both stores. **No quiet-machine run has been taken**, so this
  bullet's measurement is still owed. The one full Postgres run made here was on
  a host at load 20 to 108 and gives counts only: 18 round trips for a keyed
  decision against 13 without a key, one statement under the lock for both,
  one key row of 344 bytes a request.
* Finish with the full SQLite, Postgres and browser suites, older-release
  jobs, documentation examples, vocabulary, public tree, import contracts,
  lint, types, mutation and coverage gates. The release decision requires
  passing evidence for every route or a reviewed protocol exception with
  its own repeat test. No production data is needed to build that evidence.

## First implemented changes and measured costs, 2026-12-12

The keyed action stores the ask's closed disposition, reason and release check in
its versioned result kind. Its two ids stay as before. An earlier key that names
only its original proposal cannot establish the later judgment. The new engine
returns a terminal conflict and asks for a fresh authorization. Older processes
do not recognize the new kind. Quiesce mixed writers and retries before this
transition and test the old reader against an actual key. No table, chained
event or released pin changed in this step.

Hold writers can recover a committed hold and its fingerprint in the opening
read when readers are busy. A repeated receipt binds its key to the original
event. An unclaimed partial yields to one owner with a fresh lease. The parent
guard checks the random ownership token, generation, expiry, scope, route and
fingerprint. The same identity check gates cleanup. The extra active-owner
test covered deletion and re-reservation at the same generation. A receipt
report reads the decision's organization through the existing event join,
saving the extra row. The lock check passed its original ceiling.

Retention of 164 expired 50-part keys previously required 32,800 SQL
parameters. The new sweep deletes at most 8,191 four-column child keys per
statement, rechecks expiry, skips locked parents on Postgres and only then
removes parents with no parts. An additional unexpired key with 50 parts
stayed intact on SQLite, direct Postgres and PgBouncer.

The outcome route now commits an optional key with the update and event.
The key stores the decision id, unique event predecessor and exact event
digest. A replay reads that scoped event and checks its digest. It cannot
replace the current observed label. For a new keyed outcome the Postgres
ratchet measured 761 parameter bytes and 24 parameters in the one statement,
up from 352 and 9 on the unkeyed path. The 15 additional columns are
`KEY_COLUMNS`, including the request fingerprint and result references.
Only those two measured maxima change in `lock_bytes.json`. Joining the clock
and key into the decision lookup keeps the existing seven-row limit. The
statement limit stays at one. The changed shapes include the receipt no-op
which writes a key without a second receipt.

The two approval kinds and both revocations use the same guarded event
references. One write still commits everything. The scoped live-row lookup
shares the key's opening row on revocation. Each grant that previously had no
row to read returns one key lookup row. The measured Postgres maxima are
1,156 bytes and 31 parameters for a governance grant, 1,125 and 30 for a
registry grant, 739 and 25 for a governance revocation, and 774 and 25 for a
registry revocation. In each case 15 parameters are the key. The tests retry
after revocation and a new grant, with the caller and organization checked at
each attempt. The new public client accepts a single existing session bound to
one organization, without a second bearer credential.

Reviews retain the first predecessor and final hash for the entire group
of resolution events. Feedback reuses the immutable event pointer, even
after the rating is superseded. A retry reconstructs only an intact scoped
group. It never opens a sealed note. The tests cover withholding, erasure,
a correction, a changed request under one key and transport cuts before
and after commit. The new feedback measurement is 1,416 parameter bytes
and 38 parameters, including the 15 key fields and the two fields of a
prior rating's supersession on the same write. The decision and key lookup
share one row. Review retained its prior byte and parameter ceilings.
Both retain their original row and statement ceilings.

An erasure with a key uses the committed first event's time for its answer
and its note rows. Input-only erasures now have a replayable time without a
new column. Two indexed predecessor hashes bound the original group. The
replay checks order, hashes, organization, actor and reason. An added note
survives a retry. The encrypted, plain and dropped-connection tests passed
on SQLite and Postgres. The three new write shapes retain the existing
one-statement limit, 18-row opening and 2,176-byte, 63-parameter ceilings.

A grade returns a single nonnegative count. It is kept as the closed,
versioned result kind `grade/1/<remaining>` on the existing expiring key.
Only a canonical decimal count below 2^63 is valid. The ids are the
original event locator. The replay checks that the same labeller still
holds the assignment's membership, even after the round closes. No text,
labels or salt are read on replay. This single scalar needs no detail row
or separate purge. The measured Postgres maximum changes from 780 bytes
and 11 parameters to 1,226 bytes and 26 parameters, the 15 key fields on
the same write. The key lookup shares the existing count row. The limits
remain one statement and nine rows.

The two-item grade fixture covers a report field absent from the /5 test
inventory. With two raters giving (yes, yes) and (no, yes), the published
0.5.0 wheel's `measured` recorded an estimate of -0.333333 and
`interval.reason` equal to "undefined in 494 of 2000 resamples" at seed 41.
With opposite binary ratings on two items, the same wheel's judge interval
runs from -1 to 0, with no draws dropped. The rating, statistics and written
report modules are identical to v0.5.0. The pin adds the existing explanation
and the high and low bounds on the two judge variants to its compatibility list.
The released schema, document keys, event kinds and value sets are unchanged.

The five administrative removals now commit the key with the event and
the row changes. The server verifies the original event before returning an
empty 204. No secret, address or path is retained for the reply. Removing
a membership also revokes its open invitations. Client revocation keeps
the existing token-row locks and deletes those rows. All five cases pass
with a cut before or after commit, replacement records and a second
organization. Each adds exactly the 15 parameters of the same key guard.

| Operation | Previous bytes / parameters | Keyed bytes / parameters |
|---|---:|---:|
| End membership | 696 / 20 | 1,127 / 35 |
| Revoke invitation | 354 / 10 | 786 / 25 |
| Revoke API key | 421 / 10 | 789 / 25 |
| Revoke client and delete its token | 534 / 11 | 922 / 26 |
| Clear connection | 452 / 17 | 876 / 32 |

The opening row limits and the single write remain unchanged. Seven
write shapes cover clients with or without tokens and removals with or
without invitations. The Postgres and SQLite selection passed 793 checks
with one skip, including the lock inventory and the client contract.

The notice route still chains once per person and version. When supplied,
the request key remembers the original version and whether a person was
asked. It commits even for a cached acknowledgement or a non-person who
is never asked. The first use reads one key row even when the event is
absent. Postgres measured seven opening rows, up from six, 548 parameter
bytes and 22 parameters, up from 291 and seven. The key-only and key plus
event variants both use one write. The original public text comes from
the notice version table, never from a new notice.

Five more account operations commit a key in the existing write. Issuance
and invitation replays return original metadata with the value or link
marked `shown_once`. A rotation links the new key's creation directly to
the predecessor's rotation event using both hashes, including the original
overlap expiry. A registration keeps a digest of the public token endpoint.
Replacement replays retain the public key summaries and number of tokens
invalidated that time. A later token remains usable. All five operations
retain one write. Two openings that previously needed no business row
now read one key row.

| Operation | Previous bytes / parameters | Measured keyed bytes / parameters | Opening row limit |
|---|---:|---:|---:|
| Create invitation | 702 / 15 | 1,069 / 30 | 7 |
| Create API key | 786 / 17 | 982 / 32 | 7 |
| Rotate API key | 1,177 / 27 | 1,549 / 42 | 8 |
| Register Backend Services client | 1,662 / 15 | 2,140 / 30 | 7 |
| Replace client keys | 1,438 / 14 | 1,838 / 29 | 9 |
| Handle access request | 808 / 25 | 1,304 / 40 | 12 |
| Replace membership roles | 403 / 9 | 929 / 24 | 15 |

The last two measurements come from the lost-response cases in
`tests/test_membership_retry.py` on PostgreSQL. Each adds the 15 fields of
one committed key in the existing statement. Handling a request adds one
opening row. A grant binds its adjacent membership event and the creation
facts. A subsequent sign-in cannot add identity information to the
replayed answer for a pending membership. Every retry still requires the
administrator's current authority.

The two joining operations use `@person` only as the key's scope, outside the
organization grammar. Their fingerprint includes the original target or token.
An access request reserves before checking eligibility. The same parent update
commits a real request with the user and events, or only acknowledges an
existing or masked request outside the chain lock. A stale owner does neither.
Invitation acceptance reserves in the grant, retaining a reference to its
event and a digest binding the original membership. Replay checks the live
grant, the acting person and the verified address. It omits session selection.

New-user and lost-response tests on Postgres measured 877 bytes and 34
parameters for a join request (formerly 674 and 25), and 1,654 bytes and 53
parameters for acceptance (formerly 1,169 and 38). Acceptance adds one opening
row for the key. Neither adds a statement between the chain lock and commit.

### Connection revision evidence, 2026-12-12

The combined CDS, evaluation and store tests also exercised a longer
action proposal reference (1,398 bytes at the existing parameter count)
and three multi-order decision writes with ordered child keys. Each
retains one statement under the lock.

The PUT now commits its result reference with the exact set event. An
unchanged KEEP uses the preceding event and writes only the request key.
An indexed read of the last set or clear is joined to the key lookup in
the transaction opening. The old path and token never enter a replay row.
A later revision at the same address is still a replacement.

The 198 focused tests on SQLite and Postgres covered two callers arriving
together, retries before and after commit, missing or inconsistent records,
operator grants and loss of authority on restart. The largest measured
opening and write used nine returned rows, 41 parameters and 1,801
parameter bytes with an origin grant. The former maxima were eight, 26
and 1,058. Each form keeps the single statement under the lock. The two
new shapes are the key alone and the key with its connection and events.
The 19 Chromium checks included lost replies, truncated JSON and busy
resends. The connection check remains a fresh probe.

The follow-up review reproduced a stale cache after recovering a committed
PUT or DELETE. Recovery now invalidates the cache when the confirmed owner
is the current writer. An ordinary retry leaves the cache alone. The
request-specific digest of the set evidence added 65 parameter bytes,
bringing the observed maximum to 1,866 bytes at the same 41 parameters.
The decision and evaluation work digests include the change event hash
selected with the connection. Two replacements by the same person in the
same millisecond are distinct revisions even when their public fields match.
An admission refusal during a concurrent PUT checks for the winner before
returning a terminal response.

### Job creation and proposed test decisions, 2026-12-12

The review dataset reservation records the version and an opaque digest
of the ordered candidate selection. The selector follows the same order,
limit and eligible agent lineage as `labelled`, including skipped rows,
and observes whether a protected input exists without opening it. An
ordinary input read adds an event without changing this digest. Recheck
the selection before opening inputs and in the snapshot used for source
validation. The locked opening then compares that snapshot's head.
A completed retry checks the indexed creation event, caller binding and
metadata without opening the sealed body. It keeps the original skip
count even after new reviews or erasure.

Job creation reserves the id with the reference to the selected build,
dataset and variants. The guarded write commits the quota, queued job and
creation event. The original answer comes from the same immutable fields
on creation and replay. It carries no report or case body. A subsequent
job read supplies current progress. An improvement job also binds its
reader requirement. A proposed test decision is reconstructed from its
specific event after later changes, with the current reader permission.

The two-backend fixtures measured 37 parameters and 1,477 parameter bytes
for creation, 30 and 1,275 for a proposed test, and one additional key
lookup row for the choice. A full run of the 40-case named fixture
exercised a 115,540-byte report save. This increases the sample size of
the earlier report test. The one-statement ceiling and 1 MiB bound remain.

### Signed-in store administration and SMART integration, 2026-12-12

Author key registration and revocation, promotion, retirement and draft
withdrawal commit a single-use request key with the operation. The result
binds the original administrative projection and the event reference. The
read of a replacement checks the retirement and promotion in event order.
Current identity, access and organization are required on every retry.
A successful replay only refreshes the original organization's serving cache.

The combined targeted run on SQLite and Postgres passed 274 checks. In
the new in-write forms the job measured the following maximum parameter
bytes and counts. Registering a key took 1,035 bytes and 28 parameters,
revoking one took 884 and 24, promoting a version took 2,144 and 51,
retiring it took 1,108 and 28, and withdrawing it took 964 and 25.
Each adds the 15 fields of the key row. All previously measured forms
remain covered. Three additional SMART decision write combinations carry
the key alongside the decision and its event, with optional inputs and
first-use settings. Statement and row ceilings are unchanged.

The dashboard holds the action's key, principal, organization and request
body through a lost or truncated answer. The combined browser selection
passed 28 checks. The separate SMART path holds the launch through a lost
reply and refuses a replaced launch. Six two-instance exercises confirmed
the first reservation survives the interrupted request, the successor
uses that decision id and a second lost reply adds no new decision.

### Combined job-step observations on 2026-12-12

At `3f51930e` the integrated SQLite and Postgres selection passed 358
checks, including cut replies through PgBouncer. A protected slice save
used one statement, 36 parameters and 3,075 parameter bytes at the
measured maximum. A completed report used one statement and 40 parameters.
The receipt shares the conditional write with the job, report and audit
event. One progress path also records the actual usage. The measured row
counts and held statement budgets remain unchanged. The larger parameter
counts and three newly observed statement shapes are in the lock inventory.

### Interrupted model work

The active claim is written in the same transaction that starts a slice.
An ordinary worker that disappears can leave paid work behind just like a
keyed one. A later caller needs confirmation after that claim expires.
A reported zero-send local failure can release the claim and preserve
an earlier pause, including a reviewed claim from the previous writer.
An absent meter cannot establish that no call was sent.

The deciding worker keeps the charge for an interrupted case alongside
the completed cases until it constructs the slice. During progress
publication, explicit state tracks submitted input-read batches, the
writer session responsible for the charge and any independent usage
transaction. An exception before submission can record that usage once.
An unknown commit outcome must never trigger another charge. The checks
in `tests/test_job_payment_recovery.py` interrupt the ledger, quota return,
source validation and save, including after a confirmed commit. A process
killed before writing can still lose its in-memory usage. The surviving
marker can prevent automatic repayment but cannot reconstruct a lost meter.

On `bf56b657` the interrupted-save fixture at `tests/test_job_payment_recovery.py`
recorded 3,169 parameter bytes for `JobStore._keep` on Postgres, 94 more
than the earlier fixture. An isolated second capture of the three post-commit
variants reproduced 3,169. This path keeps progress, its paid pause, usage
and the caller's receipt together. The measured bound now includes this
case. The statement count stayed at one, the parameter count at 36 and
the locked opening at seven rows. No other site changed in the capture.

### Interrupted job saves and caller recovery

At `07bd5d4d`, a confirmed rollback clears the writer's submission evidence
before the next retry wait. A read batch advances once after a successful
retry. In the compound SQLite checks a source erased during backoff left
the original three calls counted, and the attempted batch sequence
`1, 1, 2, 3` produced one receipt per source. An uncertain submission
continues to block a second write.

Independent review also distinguished a metered 429 from a paid call when
the input audit write fails. At `b10934b1` all twelve controls in the
[usage handoff tests](../../tests/test_job_usage_handoff.py) passed on
SQLite and direct Postgres. A first refused send stayed counted with
zero priced calls, no quota consumed and no payment warning. Losing an earlier completed case or a paid
draw still required consent. SQLite refused the actual COMMIT. The
Postgres control stopped the writer before submission. An in-memory
meter lost before any durable record cannot be recovered by these checks.

The [transport matrix](e4-transport-matrix.md) keeps interrupted responses
separate from database outcomes and from a fresh authorization to perform
an effect.
