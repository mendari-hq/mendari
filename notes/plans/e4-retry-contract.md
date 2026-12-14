# Wave E4: the retry contract, build plan

The plan for [ADR-0037](../../docs/decisions/ADR-0037-the-retry-contract.md), the design,
revised with it after the independent design review of 2026-12-08 and the focused re-check
of that revision (N1 to N9). It covers statements 2 and 3
of `docs/engineering-standard.md`. The record holds the decisions and their reasons; this page
holds the order of work and what each step must not break.

## What holds across every step

- **Tests first.** Each phase's first commit holds its tests, seen to fail. The one exception
  is the whole permanent scenario (`test_one_assignment_through_two_instances`), which lands in
  phase 1 marked `xfail(strict=True, reason="E4 phases 2 to 4")` and is unmarked when they
  merge. Nothing else is marked `xfail` or skipped.
- **No policy change.** The demo agent's evaluation stays at 326 of 600 automated. A decision
  changes only where it raced a covering stop, and there it is capped.
- **No dependency.** `uv.lock` is unchanged: httpx, cryptography and hypothesis are already in
  it.
- **The lock.** A site of `tests/baselines/lock_ratchet.json` rises only where the record says
  so, by the amount it says, recorded with `MENDARI_LOCK_RATCHET=update` and explained in the
  pull request:
  - phase 1: none. The stops are subqueries of the opening read (`_Decisions.record`, 1) and of
    `_decision`'s `SELECT` (`_Review.propose_action`, 6).
  - phase 2: +1 at each keyed one-write site, the reservation's insert, when a key is sent:
    `_Governance.hold_automation` 3 to 4, `lift_hold` 4 to 5, `revoke_approval` 4 to 5,
    `revoke_registry_approval` 4 to 5, `approve_automation` and the registry approval's,
    `_Review.resolve_review` 9 to 10, `record_outcome` 4 to 5, `_Feedback.record_feedback` 7 to
    8, `record_card_feedback` 4 to 5 (the per-item natural key), `_Retention.erase_input` 8 to 9,
    the connection's set and removal, the notice's acknowledgement, the written labelling, and
    the registry's one-write routes. The build lists every site it finds, and no other rises.
  - phase 3: two new sites, `start` and `receipt` (online actions only).
- **Round trips.** `tests/baselines/round_trips.json` gains the keyed, replay, start and
  receipt scenarios, recorded with `MENDARI_ROUND_TRIPS=update` and explained. Unkeyed
  scenarios do not change.
- **Gate code.** `core/policy.py` gains `ONLINE_EFFECTS` (pinned in
  `tests/test_gate_constants.py`) and `check_of` and `start_required` (measured by mutation,
  with no new equivalent mutant). Nothing else outside `core/policy.py` decides `chk` or whether
  a start is required.
- **Imports.** `mendari.client`, `mendari.release_format` and `mendari.retrying` stand alone:
  they join the contract that `errors`, `parallel` and `agent_kit` keep.
- **Telemetry.** No key, fingerprint, token or salt reaches a log, span, metric or error. The
  canary test carries each.
- **Vocabulary and tree.** `tests/test_vocabulary.py` and `tests/test_public_tree.py` pass.

## Order

E3 comes first where the two meet. E4 adds predicates to the write E3 leaves:

- On stage 1, the stops are facts of the opening read, and the reservation's fence is a sibling
  of the one statement.
- If E3 moves to one round trip, both become guards inside that statement, and a group reads
  its members' stops before hashing (ADR-0037, section 1, point 4).

Phase 1 needs only stage 1, which is merged. Phase 2 needs ADR-0036 merged: the reservation,
takeover, release and purge run through its pool for unchained writes, and its inventory and
pool sizing must count them. If ADR-0036 slips or changes, phase 2 waits.

| Phase | Ships | Mark |
|---|---|---|
| 1. The line: the hold-line scenario and the strict-xfail whole scenario, the protocol model bound to traces, stops under the lock (each by what it changes), the earlier commit first, the rebuild, re-judged repeats, ids drawn once, `check_stop_order` with its `order` class | may merge alone, and may be released alone | none: pins unchanged, proven |
| 2. Keys: tables (parent and parts), reservation, fresh read, fence, takeover, release, `partial`, replay, the guard's look-up, upstream keys, natural keys, CDS derived keys | after ADR-0036; with 3 and 4, one pull request | `mendari-engine/4`, `mendari-registry/3` |
| 3. Releases (`mendari.release/1`, `release_format.py`, keys with introductions) and receipts (`start`, `receipt`, online only) | with 2 | the same raise |
| 4. `mendari.client` on `Retrying`, Mendari's own clients on keys, the CI job `retries`, docs, the standard's rows, production evidence | with 2 | the same raise |

## Files each phase touches

- **Phase 1:**
  - `core/audit/_write.py` (typed literals, the stops' facts, expiry against the chained time);
  - `core/audit/_decisions.py` (`StopsMoved`, the earlier commit first);
  - `core/decision.py` (the policy tail as one pure function, the rebuild, ids drawn once);
  - `core/audit/_review.py` (stops in `_decision`'s `SELECT`, `vouched` and `automating`, the
    repeat);
  - `core/audit/_governance.py` and `server/governance_routes.py` (a hold's id drawn once;
    `active_approval` ordered by the latest expiry, as the opening read is);
  - `server/serving.py` (`approved_override` keeps the id of the approval decided under,
    outside the record);
  - `core/audit/_order.py` (new) and `_verify.py` (the `order` class, `legacy`);
  - `server/scheduled_routes.py` (the nightly check, `audit.order`);
  - `tests/sim/` (the protocol model and its trace check, the seeds recorded again and turned,
    PF-9).
- **Phase 2:**
  - `core/audit/_schema.py` and the migration (`idempotency_keys`, `idempotency_parts`);
  - `hub/registry.py` (`hub_idempotency`, natural keys);
  - `hub/sites.py` and `hub/site_reports.py` (a resent signed record answered as the first);
  - `server/idempotency.py` (new: `ROUTES`, the middleware, the replay builders; the
    reservation, takeover and release inside `core/db.py`'s `repeatable()`, so a busy store
    after them is still `503` with `Retry-After`, never `PartlyDone`);
  - `server/guard.py` (the header key's look-up before the slot and the limits);
  - `server/decide_routes.py` (the CDS route's per-order `charge` skipped on a replay);
  - the routes' modules, each giving its results and replay;
  - `standards/cds_hooks.py`, `core/audit/_feedback.py` (the derived key's stable parts; the
    per-item feedback key);
  - `providers/agent.py` (the upstream key);
  - `core/audit/_retention.py` (purge);
  - `server/security_log.py` (the `idempotency` field);
  - `tests/pins/`, `tests/support/older.py` (0.3.3, and a phase-1 release if one is made).
- **Phase 3:**
  - `mendari/release_format.py` (new: format, caps, verifying; nothing of Mendari imported);
  - `core/releases.py` (new: signing, the key set and its introductions);
  - `server/action_routes.py` (new: `start`, `receipt`) or the decisions' routes;
  - `server/landing.py` or a well-known route (the key set);
  - `cli.py` (`mendari release-key rotate`);
  - `core/policy.py` (`ONLINE_EFFECTS`, `check_of`, `start_required`);
  - `standards/audit_fhir.py` (the two kinds);
  - `core/failpoints.py`, `hub/client.py`, `server/recalls.py` (`upstream.registry.*`);
  - `docs/security/effects.md`;
  - the release key's settings, `MENDARI_RELEASE_KEY`, `MENDARI_RELEASE_NEXT_KEY`,
    `MENDARI_RELEASE_PREVIOUS_KEYS` and `MENDARI_RELEASE_TTL_S`: `settings.py` (read and
    checked), `install.py` (the installer generates the key), `deploy/site/mendari-site`
    (passed to the engine), and the settings tables of `docs/deploying-with-phi.md` and
    `docs/guides/install-at-your-site.md`.
- **Phase 4:**
  - `src/mendari/client/` (new);
  - `src/mendari/retrying.py` (keys, and its docstring);
  - `hub/client.py` and `sandbox/` (keys sent);
  - `pyproject.toml` (the stand-alone contract widened);
  - `.github/workflows/ci.yml` (the job `retries`);
  - `docs/guides/api.md`, `docs/guides/authoring-an-agent.md`, `server/api_docs.py`;
  - `docs/engineering-standard.md`, `docs/security/threat-model.md`,
    `docs/operations/incident-runbook.md` (the input hash key's and release key's rotations),
    `CHANGELOG.md`;
  - `docs/decisions/ADR-0023-*.md` and `CLAUDE.md` (the client calls only the runner's
    callable; the server runs no effect).

## Tests, by name

| Test | Phase | Holds |
|---|---|---|
| `tests/test_retry_contract.py::test_the_hold_line_through_two_instances` | 1 | the hold line, no keys, each database, each PHI mode |
| `tests/test_retry_contract.py::test_one_assignment_through_two_instances` | 1, strict-xfail until 4 | the whole contract, each database, each PHI mode |
| `tests/sim/protocol_model.py` | 1 | every interleaving of three claimants, two parts, a crash, a takeover, a hold; the simulator's traces checked against it |
| `tests/test_stops_moved.py` | 1 | each stop kind's rebuild equals a decision made under it, field by field; a registry agent's rule BLOCK and a risk approval swapped in flight rebuilt; the earlier commit first; expiry against the chained time |
| `tests/test_stop_order.py` (new) | 1 | `check_stop_order` through `audit verify` on planted chains: each stop flagged; a re-approval ends a revocation's window; a configured override never flagged; an old chain's race `legacy` |
| `tests/test_write_literals.py` | 1 | the opening read takes only typed ids |
| `tests/test_idempotency_routes.py` | 2 | every mutating route listed, writing GETs measured; each sent twice, the answer dropped around its commit |
| `tests/test_replay_matrix.py` | 2 | what a replay carries and why, by mode; `409`, `410`, `422`, `503`; a replay at the cap's edge; a busy store after the reservation answered `503` with `Retry-After` and the resend doing the work with the same ids; a CDS derived-key replay not charged per order |
| `tests/test_idempotency.py` | 2 | reservation, fresh read, fence, takeover (lapsed, `released`, `partial`), release keeping the ids (a delete only where nothing upstream was asked), parts, `partial`, direct and through PgBouncer; a rotation forgets |
| `tests/test_release_tokens.py` | 3 | format, caps, trust rule, lifetime, skewed clock, rotation across two instances, no token on a replay |
| `tests/test_effect_receipts.py` | 3 | online only; who may; one start for each action; refusal under a stop; tokens off; receipts; the unresolved list |
| `tests/test_client_contract.py` | 4 | the client against every keyed operation, answers dropped, tokens on and off; keyed calls bounded by the deadline, not `TRIES`; a `409` in progress waited out; a `not_replayed` token followed by a fresh ask |
| CI job `retries` | 4 | 10,000 requests (SQLite), 2,000 (Postgres): duplicate effects 0, writes after a covering stop 0, recovery time, traces against the model |

Existing files gain cases:

- `test_hold.py`: a hold whose cut commit committed is one hold (phase 1).
- `test_action_decisions.py`: a repeat after a hold, and after a registry approval's
  revocation (phase 1).
- `test_reference_model.py`: the order function's cases, moved with it (phase 1); starts
  (phase 3).
- `tests/sim/planted.py`: PF-9 (phase 1), PF-10 (phase 3).
- `test_agent_provider.py`: the upstream keys, byte-identical across a takeover (phase 2).
- `test_hosted_data.py`: the key tables' purge, beside retention's batched purge (phase 2).
- `test_deploy.py`, `test_site_install.py`: the release key's settings documented, generated
  and passed (phase 3).
- `test_telemetry_canary.py`: the key and the token (phases 2 and 3).
- `test_writer_pin.py`: the marks (phase 2).
- `test_older_releases.py`: every release before the raise fenced (phase 2).
- `test_gate_constants.py`, `tests/baselines/mutation.json`: `ONLINE_EFFECTS`, `check_of`,
  `start_required` (phase 3).

## Phase 2 as built, and what it leaves (2026-12-08)

Built on `e4/phase-2-keys`, with the review's fixes: the tables and marks, reservation, fresh
read, fence, takeover, release, `partial`, replay, the guard's look-up, upstream keys (a
decision's, a stored evaluation job's case's `eval:<job id>:<case>`, a check's `check:<id>`),
and the purge. A key past its day is taken over in the insert itself (`reserve` and
`reserve_in`), so no route refuses a key for a row retention has not purged; a write that met
its key taken is answered from the row, settled once more as new where nobody holds it, and
`503` with `Retry-After` after that, never a `409` without one. Tested: a hold's write meeting
its key committed (`KeyRaced`, then the replay), a decision taken over before its record
(`ClaimFenced`, `409` with `Retry-After`), a replay at the daily cap's edge, upstream keys
byte-identical across a takeover, `test_idempotency.py`'s store tests through PgBouncer, and
`round_trips.json`'s keyed decision (open and signed in), its replay and a keyed hold.

Invariant W: `idempotency_keys` is written under the lock (`reserve_in`, a record's guard) and
outside it (`reserve`, `take_over`, `release`, `partial`, `forget`, `purge`): listed in
`tests/test_lock_tables.py` as `known`, removed by E3's batch 3, which sends each of those
statements with its `COMMIT` (W's (d)). Each is one statement now (the purge two, each in its
own transaction on the unchained pool), but `reserve`'s and `forget`'s parts, which no route
makes yet.

Not built in phase 2, each with its reason:

- **A keyed run of `bench_chain`.** Its baseline is taken on a quiet machine (`CLAUDE.md`); the
  machine this phase was built on was shared and loaded. It is taken with phase 4's numbers,
  before the pull request of phases 2 to 4.
- **`test_idempotency_routes.py`, each route sent twice with the answer dropped around its
  commit.** The dropped answer is the client's to make, and phase 4's `test_client_contract.py`
  makes it against every keyed operation. Phase 2 holds the server's side of it: a resend after
  a commit (each keyed route's replay), after a commit the resend's look-up missed
  (`KeyRaced`), after a busy store at the record (`released`, then the takeover) and after a
  takeover mid-record (`ClaimFenced`).
- **The guard's two look-ups of a new key.** A keyed decision costs 12 round trips and 3
  sessions more than an unkeyed one (`round_trips.json`): the guard's look-up, the middleware's
  second look-up of a key the guard found none of, and the reservation. The second look-up can
  go (the reservation's fresh read covers a row that came meanwhile); left for phase 4's
  numbers, measured against this baseline.
- **The pooler trial on Neon** stays with the owner (below).

## Phase 3 as built, and what it leaves (2026-12-08)

Built on `e4/phase-3-releases`, with the review's fixes. Each of ADR-0037's phase-3 items, and
what holds it:

- [x] Both test files first, failing: `tests/test_release_tokens.py`,
  `tests/test_effect_receipts.py`.
- [x] `mendari.release/1` in `mendari/release_format.py`: claims, caps, trust rule, lifetime and
  a skewed clock; a replay carries no token, a repeated ask a fresh one
  (`tests/test_release_tokens.py`, `tests/test_fuzz_core_parsers.py`).
- [x] The key set, its introductions and the three-step rotation across two instances; an
  introduction made for another issuer than the deployment's stops the server, and a previous
  key checks tokens only while its day lasts (`tests/test_release_tokens.py`).
- [x] The four settings in `settings.py`, `install.py` (the key generated) and both settings
  tables (`tests/test_deploy.py`: each a row of the operations guide's table, and named by the
  install guide's; `tests/test_site_install.py`: the key generated). `deploy/site/mendari-site`
  needed no change: it passes the whole `.env` to the engine.
- [x] `ONLINE_EFFECTS`, `check_of`, `start_required` pinned and mutated
  (`tests/test_gate_constants.py`, mutation 100%).
- [x] `start` and `receipt`: who may, one start for each action (a repeat answered `started`
  before the stops are judged), each stop the start reads shown to matter (a registry approval
  revoked, a risk approval revoked or expired, a hold the read before the lock missed: each test
  fails with that read removed), `agent_changed`, tokens off, receipts, the unresolved list (an
  hour's floor for unstarted releases too, none before `mendari-engine/4`)
  (`tests/test_effect_receipts.py`).
- [x] `check_stop_order` covers `action.started`; PF-10 (`tests/sim/planted.py`).
- [x] `docs/security/effects.md` held to the outbound calls; `upstream.registry.*` fail points.
- [x] One answer for every caller of an ask: `Decision.authorize_action` gives `check` and never
  the store's `_release` (the MCP tool included, `tests/test_mcp.py`); `gov` named by one rule
  (`release_gov`) on `/decide` and `/actions`.

Deviation from ADR-0037, now amended there (section 5): a start with tokens off and every receipt
name the action's decision (`decision_id`), as there is no index from an action's id to its
decision. The marks: phase 3 extends the unreleased `mendari-engine/4` pin with
`action.started` and `action.effected`; no mark is raised.

Not built in phase 3: a way to close a release nobody ran (it stays listed until newer actions
push it out of the 500 events read: no event records that a runner chose not to run an action).

## Phase 4 as built, and what it leaves (2026-12-08)

Built on `e4/phase-4-client`. Each of ADR-0037's phase-4 items, and what holds it:

- [x] First commit: `tests/test_client_contract.py`, with the stale claimant's interleaving
  (`tests/test_idempotency.py`) and the whole scenario unmarked.
- [x] `mendari.client` (`Client`, `Releases`, `run_action`) on `mendari.retrying` and
  `mendari.release_format` only (an import contract of its own; `retrying` joined the
  stand-alone one). Tokens off and on: every keyed route of the server's table is a client
  call and documented; lost answers before and after the server's work, and a cut at the
  commit, done once for each keyed write; a keyed call asked past `TRIES` until its deadline;
  a `409` in progress waited out and the key taken over; a `not_replayed` token followed by a
  fresh ask; a stripped token refused once tokens were seen; an unknown key read again at most
  once a minute; an offline action not run once its token aged past its lifetime on the
  monotonic clock; an online action run once, with its start and receipt.
- [x] `hub/client.py` keys each registry write (`/v1/`); the pilot check keys its decisions.
  The sandbox's FHIR, SMART and CDS clients send none: those routes are `pending` and answer a
  key with `400`.
- [x] `retrying.py`: keys and the deadline, its docstring changed (`tests/test_retrying.py`).
- [x] The CI job `retries` (`tests/support/retries_job.py`), its numbers below.
- [x] `test_one_assignment_through_two_instances` unmarked and passing on SQLite and Postgres,
  in each PHI mode.
- [x] Statement 2 of the standard held; statement 3's "still to hold" is only the hosted
  nightly order check. The threat model's S29 (release tokens) and T20 (replays).
- [x] `api.md`, `api_docs.py`, `authoring-an-agent.md`, the runbook's key rotations, the
  changelog, ADR-0023 and the project's rule.
- [x] Phase 2's leftovers: the guard's second look-up of a new key dropped (a keyed decision
  26 to 22 round trips open, 30 to 26 signed in with encryption); the kit and the starters
  answer a key once; the stale claimant's interleaving with a takeover; the dropped-answer walk
  over every keyed route (`test_each_keyed_write_whose_answers_are_lost_is_done_once`).

The `retries` job on this machine (2026-12-08): SQLite, 10,005 requests, 2,119 decisions, 3,065
releases, 946 starts and receipts, 983 answers dropped, 3 kills recovered in 27.5, 27.6 and
29.9 s, 0 duplicates, 0 after a stop, 0 refused by the model, 9.7 minutes at load 17; Postgres,
2,000 requests, 425 decisions, 619 releases, 194 starts and receipts, 191 dropped, 2 kills
recovered in 27.3 and 27.6 s, zeros, 2.8 minutes at load 17. A kill recovers once the key's
lease lapses (27 s at the least decision deadline).

Not built in phase 4: the CDS hook's derived key and the per-item feedback key (those routes
still refuse a key), a keyed run of `bench_chain.py` (it needs a quiet machine). The owner's:
the hosted pooler trial, the hosted release key, and the first nightly order check.

## Numbers each phase reports

- Decisions a second at 0, 1 and 5 ms, on Postgres and on SQLite (phase 2 adds a keyed run on
  each, so the reservation's second write on SQLite is measured).
- Round trips for an unkeyed and a keyed decision, a replay, a start and a receipt, and under
  the lock.
- Rebuilds under a hold storm.
- The four seeds: nothing found.
- Duplicate effects in the `retries` job, and the time to recover a key after a kill.
- A token's size and the time to sign and verify one, with the machine's load beside each.
- CI's minutes.

## Waits on someone outside the code

- **ADR-0036.** Its review and merge, before phase 2.
- **The pooler trial.** Done 2026-12-08 on a throwaway Neon preview branch, all 25 cases ok on
  both routes (`e3-trials/results/e4_hosted.jsonl`; a reservation about 3 lone trips, as on the
  containers). It was asked for before phase 2 merges,
  including the fresh read after an empty reservation:
  `uv run python notes/plans/e3-trials/e4_keys_through_pooler.py --hosted --direct-url <direct>
  --pooler-url <pooled>`. On each route (straight and the pooler), in a database of its own
  made the project's way and dropped at the end: the reservation's time in lone round trips and
  one holder among 6 callers; the fresh read (a reservation that waited on another session's
  uncommitted insert of its key returns that row once it commits, its own once it rolls back);
  the fenced commit (a claimant taken over writes nothing chained, `ClaimFenced`; the one that
  holds commits under the row's id, and the chain verifies); and ADR-0028's writer fence
  (`WriterFenced`, nothing written). It passes on the containers, straight and through
  PgBouncer (`notes/plans/e3-trials/README.md`).
- **The hosted release key.** The operator sets `MENDARI_RELEASE_KEY` (Production, Preview).
  Done 2026-12-08: set as a sensitive variable, a separate random value for Production and for
  Preview, held by nobody outside Vercel (a loss is a rotation); main's code ignores it until
  phase 3 deploys.
- **The first nightly order check** was verified on 2026-12-12 against the production
  runtime logs and each deployment's Git commit. The runs at 10:00:39 UTC on December
  9, 10 and 11 ran on `78d83aa3`, `957dc07e` and `ef03b80d`, respectively. Each returned
  HTTP 200 and recorded `audit.checkpoint` with outcome `ok`. The search for
  `audit.order` and `audit.chain.broken` returned no events in the same window. The
  first deployment was 0.4.1 and includes the stop walk in `record_checkpoint` and
  the separate alert on an ordering finding. This is evidence of those nightly
  runs, independent of whether the later 0.5.0 log signer has signed a head.
