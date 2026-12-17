# Wave E3, completed: one statement under the chain's lock, everywhere

A design, for an independent design review before any code. Written 2026-12-08 on
`t3/e3-completion-plan` from `6a9a4e54`; revised the same day after that review (three lenses,
33 findings kept after verification), and again after its re-check (findings A to H): "Review",
at the end, says what was done with each. It
adds no runtime code. What it says was measured was measured with an instrument now kept beside
it (first `notes/plans/e3-shapes/`, a pytest plugin and its reader; since batch 1 the
ratchet's own records, `tests/baselines/lock_shapes.json`, `lock_bytes.json` and
`lock_rows.json`, which replaced it), and every figure it predicts says so.

It finishes wave E3 of `notes/engineering.md` past what ADR-0033's stage 1 built (`#436`, with
`#441` and `#442`) and beside two records it builds on and does not repeat: ADR-0036 (counters
on a pool of their own, accepted, being built on `eng/program-completion`: `session(counter=True)`
and `atomic()` take the `counters` pool, 2 connections, a connection wait of at most the lock's
bound, sized for one-row counters) and ADR-0037 (the retry contract, wave E4, approved after
review and re-check, `dabb476c`), whose mechanisms for the stops and the key's reservation this
plan adopts (§2.9). Statement 4 of `docs/engineering-standard.md` is its target, with statement
5's parts that E3 owns (overload, one organization against another, connections). Its decision
record is **ADR-0038** (ADR-0037 is the retry contract's), written from this plan; each of the
two records names the other by number.

**Invariants held across every batch** (each held by a check that exists today, unless named):

- **No decision changes.** The demo agent's evaluation stays at 326 of 600 automated; no cap,
  hold, policy step or model call moves. Nothing in `core/policy.py`, `core/spec.py` or
  `core/workflow_runs.py` is edited, so the mutation job's records do not move.
- **No table, event kind or payload key changes** under the marks current at each batch
  (`mendari-engine/3` and `mendari-registry/2` until ADR-0037's phase 2 raises them to `/4` and
  `/3`; then those) (`tests/pins/`, `tests/test_writer_pin.py`): every batch can be taken back
  to the release before it without a restore. The one place a design choice would change that
  (usage, D3 below) is chosen so that it does not. Chained events of one transaction share one
  `created_at`, the compatible change ADR-0033 already made for a decision's record.
- **Releases that share a database keep excluding each other.** A session that takes the
  chain's lock today and leaves it (§2.5) does so only in the second of two releases (§2.5,
  "Rollout"), so that a release beside the one before it during a rolling deploy never runs
  without the exclusion that release relies on.
- **Every row stays byte for byte what today's path writes** for the same head and time, held by
  a property test per converted site against today's code kept in the tests as the reference
  (ADR-0033 point 6's property 1, generalised).
- **E3's batches only lower baselines.** `round_trips.json` and `lock_ratchet.json` are lowered
  by E3's runs, never raised by them. ADR-0037 raises named sites (its reservation's insert on
  the one-write routes, `hold_automation` 3 to 4, its two new sessions `start` and `receipt`),
  each rise recorded in the ratchet with ADR-0037's reason; a site E3 has converted takes
  ADR-0037's additions inside its one write (§2.9), so it stays at 1, and batch 7 holds every
  site at 1, E4's included, whichever lands first. The older-releases job (`-m older`) passes
  both ways at each batch.

## 1. Where it starts: what was measured for this plan

### 1.1 The ratchet, as committed

`tests/baselines/lock_ratchet.json` (written after `#442`): 101 sites, 98 of them over one
statement. By size: 3 at 1, 7 at 2, 35 at 3 to 4, 36 at 5 to 8, 13 at 9 to 14, 7 at 15 or more
(`_Rotation._apply_inputs` 67, `WrittenStore.assign` 21, `_Accounts.first_administrator` 17,
`RegistryStore.decide_claim` 17, `AgentStore.purge` 16, `SiteReportStore.accept_submission` 16,
`SiteStore.request_ticket` 16). By module, sites / statements summed / most:

| Module | Sites | Sum | Most |
|---|---|---|---|
| `hub.registry` | 14 | 109 | 17 |
| `core.audit._accounts` | 13 | 108 | 17 |
| `core.audit._rotation` | 6 | 93 | 67 |
| `core.agent_store` | 13 | 76 | 16 |
| `hub.sites` | 7 | 55 | 16 |
| `core.written` | 5 | 44 | 21 |
| `core.audit._machines` | 6 | 27 | 7 |
| `core.audit._retention` | 6 | 26 | 8 |
| `core.audit._governance` | 7 | 25 | 4 |
| `core.audit._review` | 3 | 19 | 9 |
| `evals.store_jobs` | 6 | 18 | 5 |
| `hub.site_reports`, `hub.evaluations` | 1, 1 | 16, 13 | 16, 13 |
| the rest (`_feedback`, `_operations`, `_reports`, `_sessions`, `_verify`, `connections`, `_decisions`, the two opens) | 14 | 52 | 8 |

### 1.2 What each site runs under the lock, measured

The ratchet counts statements; it does not say what they are, and the design depends on it (a
read moves into the opening, an insert into the write, but an update whose result decides a
payload, a delete, a byte-sized parameter or a row another session can hold each need something
else). So the whole suite was run once on Postgres (`mendari-pg-test`, `-n 6`) with a pytest
plugin beside the code (`notes/plans/e3-shapes/e3_shapes.py`, removed in batch 1: the lock's
ratchet now keeps each site's shapes, `tests/baselines/lock_shapes.json`) that records, for every exclusive session, each statement's verb and table between the
lock and the commit, and keeps each site's longest session and, for each statement shape, the
most any one session of the site ran.

The run: the default selection (`-m 'not browser and not slow and not older'`), 9 min 5 s on
this machine (10 cores, `-n 6`, load 15 to 24, most of it the run's own), 15,752 exclusive
sessions recorded. For every one of the 99 sites that is not an open, the longest session it
recorded ran exactly the statements its baseline holds, so the run reached every figure the
committed baseline wrote. One test failed, unrelated to this plan and present on `6a9a4e54`:
`tests/test_packaging.py::test_the_documentation_site_lists_each_decision_record_once_under_its_number`,
since that commit added ADR-0036 without its entry in `mkdocs.yml`.

What the sites run, summed over every session each site ran (not only its longest):

- **Reads dominate.** Of the statements in the sites' longest sessions, most are reads: 21 of
  `assign`'s 21 (its longest session is one that refuses after reading), 9 of
  `first_administrator`'s 17, 11 of `decide_claim`'s 17, 12 of `request_ticket`'s 16.
- **56 of the 99 sites update or delete** (`UPDATE` at 56 shapes, `DELETE` at 12), and 16
  upsert: an `Insert` alone does not carry them (§2.2).
- **20 sites make more than one chain insert** (a kind each): staged into one (§2.1).
- **12 sites chain nothing** in any session: `AgentStore.add_part`, `begin_upload`,
  `finish_upload`, `purge`, `OrgPins.write`, `_Operations.capability_since`,
  `_Rotation.rotate_phi`, `_Verification.record_checkpoint`, and `JobStore._fail`, `_keep`,
  `_release`, `advance` (§2.5). Two stay exclusive: `purge`, to order blobs against `_insert`
  (§2.6), and `capability_since`, which needs a serializer and has no row to lock (§2.5).
  `record_checkpoint` reads no head under the lock (it verifies before, outside it; under it,
  it upserts the day's `checkpoint_statements` row, reads it back and may update it): it leaves
  with the other nine.
- **55 tables are written under a lock.** `usage_ledger` among them at four sites: the
  decision's record (in its `WITH`), `_Reports.save_report`, `JobStore._keep` and
  `WrittenStore.create_round` (`core/written.py`, `_add_usage(db, org, "evaluation", ...)` inside
  its exclusive session). The run saw three: the suite's rounds have no judge calls, so
  `create_round`'s usage branch never ran. An inventory read from runs misses the branches the
  tests do not reach, so invariant W's is built from the source (§2.7).
- **Eight sites write one table with two verbs** in the run (insert and update, or delete and
  insert, the same-table case of §2.2, flagged by the plugin's reader then and by the lock's
  ratchet since batch 1, whose report lists every such site from `lock_shapes.json`): `AgentStore.add_part`
  (`store_upload_parts`), `promote` (`store_promotions`), `_Feedback.record_feedback`
  (`feedback`), `_Machines.rotate_api_key` (`api_keys`), `WrittenStore.assign`
  (`written_assignments`: its success path ends the old assignment and inserts the new one;
  its longest session, the 21 reads, is a refusal), `EvaluationStore.publish_evaluation`
  (`hub_evaluations`), `SiteStore.request_ticket` and `withdraw_ticket` (`hub_site_nonces`: the
  housekeeping delete, which leaves the request, §2.5). Each is planned below, with T3's answer.
- **One site's mass is one kind of statement:** `_apply_inputs`'s 67 are 64 compare-and-set
  updates, a read, the retired keys' upsert and the event.

Each site, its baseline, its longest session's statements (R a read, I an insert, U an upsert,
Up an update, D a delete, C a chain insert or stage 1's write), how the design takes it to one
statement, and its batch (§5). "Longest" is the session the ratchet holds; a site's other
branches may run other statements, which the batch's property test covers.

| Site | Held | Longest session, measured | How it becomes one statement | Batch |
|---|---|---|---|---|
| `core.audit._rotation:_Rotation._apply_inputs` | 67 | 1R 1U 64Up 1C | reads into the opening, writes into one `WITH`; rows locked in the opening (§2.3), so the write sends the new values only (no compare-and-set on the old); batches bounded by bytes, one row at least (§2.6) | 4 |
| `core.written:WrittenStore.assign` | 21 | 21R | reads into the opening, writes into one `WITH`; per-user reads as one join; its success path ends an assignment and inserts one (`written_assignments` twice): two writes of one table if T3 shows that rows of one table, keyed apart, agree on both databases, else exempt at 2 (§2.2) | 5 |
| `core.audit._accounts:_Accounts.first_administrator` | 17 | 9R 3I 1U 1Up 3C | reads into the opening, writes into one `WITH`; 3 chain inserts staged as one | 4 |
| `hub.registry:RegistryStore.decide_claim` | 17 | 11R 2I 1Up 3C | reads into the opening, writes into one `WITH`; 3 chain inserts staged as one; rows projected (§2.4) | 6 |
| `core.agent_store:AgentStore.purge` | 16 | 2R 14D | candidates read outside the lock; confirmed in the opening, at most `PURGE_BATCH` (1,000) keys a session, keyed; one `Delete`; stays exclusive (it orders blobs with `_insert`, §2.6) | 5 |
| `hub.site_reports:SiteReportStore.accept_submission` | 16 | 11R 2I 1Up 2C | reads into the opening, writes into one `WITH`; 2 chain inserts staged as one; rows projected (§2.4); the nonce a unique insert, its housekeeping out | 6 |
| `hub.sites:SiteStore.request_ticket` | 16 | 12R 2I 2C | reads into the opening, writes into one `WITH`; 2 chain inserts staged as one; rows projected (§2.4); the nonce a unique insert, its housekeeping out | 6 |
| `core.audit._accounts:_Accounts.accept_invitation` | 14 | 7R 2I 2Up 3C | reads into the opening, writes into one `WITH`; 3 chain inserts staged as one | 4 |
| `hub.registry:RegistryStore.publish` | 14 | 9R 3I 2C | reads into the opening, writes into one `WITH`; 2 chain inserts staged as one; rows projected (§2.4); the archive before the lock, never where a version names it, removed when refused (§2.6) | 6 |
| `hub.evaluations:EvaluationStore.publish_evaluation` | 13 | 9R 1I 1Up 2C | reads into the opening, writes into one `WITH`; 2 chain inserts staged as one; rows projected (§2.4); `hub_evaluations` inserted and updated (§2.2, T3) | 6 |
| `hub.registry:RegistryStore.countersign` | 13 | 9R 2I 2C | reads into the opening, writes into one `WITH`; 2 chain inserts staged as one; rows projected (§2.4) | 6 |
| `core.audit._accounts:_Accounts.bootstrap` | 11 | 7R 2I 2C | reads into the opening, writes into one `WITH`; 2 chain inserts staged as one | 4 |
| `core.agent_store:AgentStore._insert` | 10 | 6R 1I 2U 1C | reads into the opening, writes into one `WITH`; blobs before the lock, the byte and upload quotas checked before them (§2.6) | 5 |
| `core.agent_store:AgentStore.promote` | 10 | 4R 1I 3Up 2C | reads into the opening, writes into one `WITH`; 2 chain inserts staged as one; `store_promotions` inserted and updated (§2.2, T3) | 5 |
| `core.audit._accounts:_Accounts.handle_access_request` | 10 | 5R 1I 2Up 2C | reads into the opening, writes into one `WITH`; 2 chain inserts staged as one | 4 |
| `core.audit._accounts:_Accounts.request_access` | 10 | 6R 2I 2C | reads into the opening, writes into one `WITH`; 2 chain inserts staged as one | 4 |
| `hub.sites:SiteStore.withdraw_ticket` | 10 | 6R 1I 1Up 1D 1C | reads into the opening, writes into one `WITH`; rows projected (§2.4); the nonce a unique insert, its housekeeping out | 6 |
| `core.agent_store:AgentStore.add_dataset` | 9 | 6R 1I 1U 1C | reads into the opening, writes into one `WITH`; the dataset's data stays in the write (not content-addressed), exempt in bytes within the request's body limit (§2.8); its quotas checked before the lock as well (§2.6) | 5 |
| `core.audit._review:_Review.resolve_review` | 9 | 4R 1I 1Up 3C | reads into the opening, writes into one `WITH`; 3 chain inserts staged as one | 4 |
| `hub.registry:RegistryStore.claim` | 9 | 5R 2I 2C | reads into the opening, writes into one `WITH`; 2 chain inserts staged as one; rows projected (§2.4) | 6 |
| `core.audit._accounts:_Accounts.add_membership` | 8 | 4R 1I 1Up 2C | reads into the opening, writes into one `WITH`; 2 chain inserts staged as one | 4 |
| `core.audit._accounts:_Accounts.bind_pending` | 8 | 4R 2Up 2C | reads into the opening, writes into one `WITH`; 2 chain inserts staged as one | 4 |
| `core.audit._base:_Base.__init__ [open]` | 8 | not recorded (an open) | current schema: its reads in its opening, 0; a schema change: exempt (§2.8) | 7 |
| `core.audit._retention:_Retention.erase_input` | 8 | 4R 1Up 1D 2C | reads into the opening, writes into one `WITH`; 2 chain inserts staged as one | 4 |
| `core.audit._rotation:_Rotation._rotate_notes` | 8 | 1R 1U 5Up 1C | reads into the opening, writes into one `WITH`; rows locked in the opening (§2.3), bytes bounded | 4 |
| `core.audit._rotation:_Rotation._rotate_written` | 8 | 1R 1U 5Up 1C | reads into the opening, writes into one `WITH`; rows locked in the opening (§2.3), bytes bounded | 4 |
| `core.written:WrittenStore.close` | 8 | 6R 2Up | reads into the opening, writes into one `WITH` | 5 |
| `hub.sites:SiteStore.add_site_key` | 8 | 6R 1I 1C | reads into the opening, writes into one `WITH`; rows projected (§2.4) | 6 |
| `core.audit._accounts:_Accounts.remove_membership` | 7 | 4R 2Up 1C | reads into the opening, writes into one `WITH`; 2 chain inserts staged as one | 4 |
| `core.audit._feedback:_Feedback.record_feedback` | 7 | 4R 2I 1C | reads into the opening, writes into one `WITH`; `feedback` inserted and, on another branch, updated (§2.2, T3) | 4 |
| `core.audit._machines:_Machines.rotate_api_key` | 7 | 3R 1I 1Up 2C | reads into the opening, writes into one `WITH`; 2 chain inserts staged as one; `api_keys` inserted and updated (§2.2, T3) | 4 |
| `core.connections:ConnectionStore.set` | 7 | 4R 1U 2C | reads into the opening, writes into one `WITH`; 2 chain inserts staged as one | 5 |
| `hub.registry:RegistryStore.add_key` | 7 | 5R 1I 1C | reads into the opening, writes into one `WITH`; rows projected (§2.4) | 6 |
| `hub.registry:RegistryStore.delete` | 7 | 4R 1I 1D 1C | reads into the opening, writes into one `WITH`; rows projected (§2.4) | 6 |
| `core.audit._accounts:_Accounts.set_membership_roles` | 6 | 4R 1Up 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._review:_Review.propose_action` | 6 | 4R 1I 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.written:WrittenStore.record_grades` | 6 | 4R 1Up 1C | reads into the opening, writes into one `WITH` | 5 |
| `hub.registry:RegistryStore.__init__ [open]` | 6 | not recorded (an open) | current schema: its reads in its opening, 0; a schema change: exempt (§2.8) | 7 |
| `hub.registry:RegistryStore.recall` | 6 | 4R 1I 1C | reads into the opening, writes into one `WITH`; rows projected (§2.4) | 6 |
| `hub.registry:RegistryStore.revoke_key` | 6 | 4R 1I 1C | reads into the opening, writes into one `WITH`; rows projected (§2.4) | 6 |
| `hub.sites:SiteStore.revoke_site_key` | 6 | 4R 1Up 1C | reads into the opening, writes into one `WITH`; rows projected (§2.4) | 6 |
| `core.agent_store:AgentStore.add_key` | 5 | 3R 1I 1C | reads into the opening, writes into one `WITH` | 5 |
| `core.agent_store:AgentStore.retire` | 5 | 2R 2Up 1C | reads into the opening, writes into one `WITH` | 5 |
| `core.audit._accounts:_Accounts.record_user` | 5 | 3R 1I 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._machines:_Machines.replace_client_keys` | 5 | 2R 1Up 1D 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._machines:_Machines.revoke_client` | 5 | 2R 1Up 1D 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.written:WrittenStore.create_round` | 5 | 2R 2I 1C (the run's rounds had no usage: 2R 2I 1U 1C with it) | reads into the opening, writes into one `WITH`, its usage in it (D3); up to `MAX_ITEMS` (2,000) items, exempt in bytes with a bound from it (§2.8) | 5 |
| `evals.store_jobs:JobStore._finish` | 5 | 2R 1I 1Up 1C | reads into the opening, writes into one `WITH` | 5 |
| `evals.store_jobs:JobStore.create` | 5 | 2R 1I 1U 1C | reads into the opening, writes into one `WITH` | 5 |
| `hub.registry:RegistryStore.create_namespace` | 5 | 3R 1I 1C | reads into the opening, writes into one `WITH`; rows projected (§2.4) | 6 |
| `hub.registry:RegistryStore.mint_token` | 5 | 3R 1I 1C | reads into the opening, writes into one `WITH`; rows projected (§2.4) | 6 |
| `hub.registry:RegistryStore.review` | 5 | 3R 1I 1C | reads into the opening, writes into one `WITH`; rows projected (§2.4) | 6 |
| `hub.registry:RegistryStore.revoke_token` | 5 | 3R 1Up 1C | reads into the opening, writes into one `WITH`; rows projected (§2.4) | 6 |
| `hub.sites:SiteStore.close_site` | 5 | 3R 1Up 1C | reads into the opening, writes into one `WITH`; rows projected (§2.4) | 6 |
| `hub.sites:SiteStore.decide_site` | 5 | 3R 1Up 1C | reads into the opening, writes into one `WITH`; rows projected (§2.4) | 6 |
| `hub.sites:SiteStore.register_site` | 5 | 3R 1I 1C | reads into the opening, writes into one `WITH`; rows projected (§2.4) | 6 |
| `core.agent_store:AgentStore.add_part` | 4 | 2R 1I 1D | leaves the lock (§2.5), if no reader needs the chain's order, over two releases | 3, 3b |
| `core.agent_store:AgentStore.revoke_key` | 4 | 2R 1Up 1C | reads into the opening, writes into one `WITH` | 5 |
| `core.agent_store:AgentStore.withdraw` | 4 | 2R 1Up 1C | reads into the opening, writes into one `WITH` | 5 |
| `core.audit._accounts:_Accounts.create_invitation` | 4 | 2R 1I 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._accounts:_Accounts.create_organization` | 4 | 2R 1I 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._accounts:_Accounts.revoke_invitation` | 4 | 2R 1Up 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._feedback:_Feedback.record_card_feedback` | 4 | 3R 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._governance:_Governance.approve_registry_agent` | 4 | 2R 1I 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._governance:_Governance.lift_hold` | 4 | 2R 1Up 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._governance:_Governance.revoke_approval` | 4 | 2R 1Up 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._governance:_Governance.revoke_registry_approval` | 4 | 2R 1Up 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._machines:_Machines.revoke_api_key` | 4 | 2R 1Up 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._operations:_Operations.record_deployment` | 4 | 2R 1I 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._reports:_Reports.save_report` | 4 | 1R 1I 1U 1C | reads into the opening, writes into one `WITH`; its usage stays in the write (D3) | 4 |
| `core.audit._retention:_Retention.erase_note` | 4 | 2R 1Up 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._retention:_Retention.purge_inputs` | 4 | 2R 1D 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._retention:_Retention.purge_notes` | 4 | 2R 1Up 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._retention:_Retention.purge_written` | 4 | 2R 1Up 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._review:_Review.record_outcome` | 4 | 2R 1Up 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._rotation:_Rotation._rotate_connections` | 4 | 1R 1U 1Up 1C | reads into the opening, writes into one `WITH`; rows locked in the opening (§2.3), bytes bounded | 4 |
| `core.audit._rotation:_Rotation._rotate_datasets` | 4 | 1R 1U 1Up 1C | reads into the opening, writes into one `WITH`; rows locked in the opening (§2.3), bytes bounded | 4 |
| `core.connections:ConnectionStore.clear` | 4 | 2R 1Up 1C | reads into the opening, writes into one `WITH` | 5 |
| `core.written:WrittenStore.next_item` | 4 | 3R 1C | reads into the opening, writes into one `WITH` | 5 |
| `hub.registry:RegistryStore.set_publisher_type` | 4 | 2R 1Up 1C | reads into the opening, writes into one `WITH`; rows projected (§2.4) | 6 |
| `core.agent_store:AgentStore.begin_upload` | 3 | 2R 1I | leaves the lock (§2.5), if no reader needs the chain's order, over two releases | 3, 3b |
| `core.agent_store:AgentStore.decide_proposal` | 3 | 1R 1U 1C | reads into the opening, writes into one `WITH` | 5 |
| `core.audit._decisions:_Decisions.chain_input_reads` | 3 | 2R 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._decisions:_Decisions.reveal_inputs` | 3 | 2R 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._governance:_Governance.acknowledge_notice` | 3 | 2R 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._governance:_Governance.approve_automation` | 3 | 1R 1I 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._governance:_Governance.hold_automation` | 3 | 1R 1I 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._machines:_Machines.create_api_key` | 3 | 1R 1I 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._machines:_Machines.register_client` | 3 | 1R 1I 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._sessions:_Sessions.end_sessions` | 3 | 1R 1D 1C | reads into the opening, writes into one `WITH` | 4 |
| `evals.store_jobs:JobStore._keep` | 3 | 1R 1U 1Up | leaves the lock (§2.5), if no reader needs the chain's order, over two releases | 3, 3b |
| `core.agent_store:AgentStore.finish_upload` | 2 | 2D | leaves the lock (§2.5), if no reader needs the chain's order, over two releases | 3, 3b |
| `core.audit._operations:_Operations.capability_since` | 2 | 1R 1I | stays exclusive (its serializer, §2.5): its read into the opening, its insert the write | 4 |
| `core.audit._retention:_Retention.purge` | 2 | 1R 1C | reads into the opening, writes into one `WITH` | 4 |
| `core.audit._rotation:_Rotation.rotate_phi` | 2 | 1R 1U | leaves the lock (§2.5), if no reader needs the chain's order, over two releases | 3, 3b |
| `core.audit._verify:_Verification.record_checkpoint` | 2 | 1R 1U (its update branch, a key rotated the same day, did not run on Postgres) | leaves the lock (§2.5): an unchained transaction, the day's row locked, over two releases | 3, 3b |
| `evals.store_jobs:JobStore._fail` | 2 | 1R 1Up | leaves the lock (§2.5), if no reader needs the chain's order, over two releases | 3, 3b |
| `evals.store_jobs:JobStore.advance` | 2 | 1R 1Up | leaves the lock (§2.5), if no reader needs the chain's order, over two releases | 3, 3b |
| `core.agent_store:OrgPins.write` | 1 | 1U | leaves the lock (§2.5), if no reader needs the chain's order, over two releases | 3, 3b |
| `core.audit._decisions:_Decisions.record` | 1 | 1C | done (stage 1); its usage stays in the write (D3); exempt in bytes, bounded by the request's body limit (§2.8) | – |
| `evals.store_jobs:JobStore._release` | 1 | 1Up | leaves the lock (§2.5), if no reader needs the chain's order, over two releases | 3, 3b |

### 1.3 What else was read from the code

- **No foreign keys** in either store's schema, and only the two chains' `seq` are identity
  columns: every id a payload names is made in Python before anything is written. So no write
  waits on a parent row's key lock, and no payload depends on a value the database generates.
- **`usage_ledger` is written under the lock and outside it, on the same rows.** A decision's
  record upserts its usage in its one statement (`core/audit/_write.py`, `USAGE_UPSERT`), under
  the chain's lock; `_Usage.add_usage` (a decision paid for and not recorded, ADR-0029) upserts
  the same row, keyed `(day, org, provider_type, purpose)`, with no lock of the chain's (on a
  reader today; on ADR-0036's `counters` pool once it merges, in its own `BEGIN`, statement and
  `COMMIT` round trips); evaluations (`JobStore._keep`, `_Reports.save_report`,
  `WrittenStore.create_round`) upsert theirs under the lock. A row held by a session outside the
  lock (stalled, frozen between its upsert and its `COMMIT`, or merely slow) makes the record
  wait for it while it holds the lock every organization shares: one organization's counter
  stalls every organization's chained writes, up to the lock's bound (5 s). ADR-0036 names this
  and leaves it here (its correction (a)). Nothing decides from
  `usage_ledger`: it is read only by the usage report (`cli.py:2023`, `server/audit_routes.py:313`);
  the caps read `org_usage`, `provider_usage` and `principal_usage`, all written outside the lock.
- **Bytes go under the lock.** `AgentStore._insert` writes every file of a version
  (`store_files`, content-addressed, an archive up to `MENDARI_STORE_MAX_ARCHIVE_BYTES`, 32 MiB
  by default, 100 MiB at most) in the exclusive session; `AgentStore.add_part` writes each upload
  part under the lock though it chains nothing; `RegistryStore.publish` writes the archive
  (`hub_archives`) under the registry's lock; a rotation batch sends up to `ROTATE_BATCH` (200)
  re-sealed inputs. At 100 Mbit/s a 32 MiB version holds the lock about 2.7 s on the wire alone.
  A decision's sealed input is bounded only by the request's body (`MENDARI_MAX_BODY_BYTES`, 4
  MiB by default, no upper limit), a dataset's data (`store_datasets.data`, not
  content-addressed) by the same, and a written round's items by `MAX_ITEMS` (2,000).
- **Reads under the lock grow with the data.** `_refuse_over_bytes` reads every row of
  `store_files` (`SELECT sha256, size FROM store_files`, no `WHERE`) and filters in Python;
  `_org_shas` reads every version's `files` of the organization; `purge` reads all of
  `store_versions` and `store_files`. Each runs after the lock is granted, so the hold grows
  with the whole deployment's data while the ratchet still counts one statement.
- **Parameters are bounded by the protocol.** Postgres takes at most 65,535 parameters in a
  statement and SQLite 32,766 variables by default. The code already batches for it where it
  knows (`WrittenStore.assign`'s `_INSERT_BATCH` of 200 rows of 7); `purge`'s deletes grow with
  the orphaned files, without a bound.
- **Several exclusive sessions chain nothing** and use the lock as a mutex for something a row
  lock or a unique key already gives (§1.2's table marks them): an upload's parts, a site's nonce
  (`hub_site_nonces`, whose housekeeping `DELETE` also runs inside a request, under the lock).
- **The registry hashes rows as read back.** `hub.registry.record_event(..., row=...)` reads the
  row the write left (`SELECT *`) and chains its SHA-256 (`_row_sha`, canonical JSON of every
  column): a write that sends its statement with `COMMIT` cannot read it back first. 28 calls pass a
  `row`, in `registry.py`, `sites.py`, `site_reports.py` and `evaluations.py`.
- **Each `_append` is an insert of its own.** A session that chains several kinds (an account's
  user, organization and membership) reads the head once since ADR-0033 but inserts once a
  kind.
- **A store's open takes the chain's lock** (`Bounds.opening`) and runs its schema check there
  (`_open_schema`): 8 statements for the engine's, 6 for the registry's, at most, over a suite
  that makes fresh databases and migrates them. An open of a current schema runs fewer; the
  ratchet does not tell them apart.
- **Connections.** Each process opens, for each store it serves (the engine's `AuditStore`; the
  registry's `RegistryStore` where the Hub runs), a pool of readers (`MENDARI_DB_POOL`, 4) and one
  of writers (`MENDARI_DB_WRITERS`, 2), `min_size` 1; an open makes one more, briefly
  (`psycopg.connect`, `core/db.py:2315`). ADR-0036 adds a third, `counters` (2), and states the
  budget: readers + writers + counters, 4 + 2 + 2 = 8 a store, 16 where the registry is served by
  the same engine, times the instances. Nothing yet tests that figure against a deployment's
  settings, adds the open's and the look-up's connections, or compares it with the database's
  and the pooler's limits: batch 8 starts from ADR-0036's formula and does.

## 2. The design

### 2.1 One shape for every exclusive session

Stage 1 gave a decision's record two round trips: the lock with its read, then the write with
`COMMIT`. This plan gives every exclusive session the same two, and nothing between them but
Python:

1. **The opening** (one round trip, the lock's): `BEGIN` with its bounds, the advisory lock, the
   session's stamps (`_STAMPS`), the head, and **the site's own reads, with parameters**, sent
   as one pipeline ended by one Sync. Today's opening read is one statement inside `BEGIN`'s
   simple-query message, which takes no parameters, so it may name only the store's own marks
   (`_write.literal`); a site's reads name request values (an invitation's token, a round's id,
   a namespace). Sent as separate extended-protocol statements in a pipeline, as `commit_with`
   already sends its write, they take parameters and stay one round trip. A read whose
   parameters come from another read is written as one statement (a join or `LATERAL`), never a
   second round trip. Stage 1's literal path stays as it is (`literal()` and its validators,
   which ADR-0037's phase 1 extends), so a read written that way rides in the pipeline unchanged.

   **The lock's wait stays measured.** Today `arrived` is `statement_timestamp()` of the one
   simple-query message that also takes the lock, so `granted - arrived` is the wait. In a
   pipeline each statement gets its own `statement_timestamp()`, and a stamps statement after
   the lock would be stamped after the grant (a wait of about 0). So the pipeline is: `BEGIN`
   and its bounds, **`SELECT clock_timestamp()` as `arrived`**, the lock, then `granted`, `xid`
   and `pid` (`_STAMPS` split in two), then the reads, then **`clock_timestamp()` as `read`**,
   whose difference with `granted` is the reads' time under the hold.

   **Every opening read is keyed and bounded:** an index's equality on the request's own keys,
   with a `LIMIT` or a key list the request bounds. A read that scans (§1.3's three) moves before
   the lock, on a reader, as a hint; where it decides something, the opening re-checks only the
   keyed part (§2.6 for the store's byte quota, batch 5 for `purge`). Batch 1's instrument
   records, per site, the rows each opening read returns and `read - granted`, held to a
   baseline for rows and reported for time.
2. **Under the lock, Python only:** check the reads, refuse as today, lay out the rows and the
   events, hash them in chain order. No I/O, nothing sealed or signed that could have been made
   before (§2.6).
3. **The write** (one round trip): one data-modifying `WITH` of the session's writes and
   `COMMIT`, one Sync, as `commit_with` sends a decision's record. Its chained rows are one
   insert, the last, in chain order (ADR-0033 point 2's rule). A session that writes nothing
   ends with `COMMIT` alone.

Statements under the lock, counted as the ratchet counts them: 1 (the write), 0 for a session
that only reads. Round trips held: 1. That is ADR-0033's form, kept on purpose: the function and
the statement that hashes in SQL, the forms that hold the lock for no round trip, stay behind
group commit's trigger (D1).

On SQLite the opening's reads run after `BEGIN IMMEDIATE` and the writes run one statement each,
in order, in process, reaching `db.statement.before` once, as stage 1's write does. SQLite has no
row locks: `BEGIN IMMEDIATE` holds the whole database for writing, so `FOR UPDATE NOWAIT` is left
out of its reads and nothing under it can wait for a row (invariant W holds there by
construction).

### 2.2 What the write takes: four kinds, not only inserts

`Session.commit_with` takes `Insert`s today. Converted sites also update and delete, so it takes
a `Write`, one of:

- `Insert` (as today, with `then` for `ON CONFLICT`);
- `Update`: a table, the columns set, and rows of `(key, values, expected)` sent as `UPDATE t SET
  ... FROM (VALUES ...) AS v WHERE t.key = v.column1 AND <the compare-and-set columns>`
  (corrected by T3, ADR-0038 point 2: the values list's columns are `v.column1`, `v.column2`
  ...; the named-column alias `AS v(id, ...)` is a syntax error on SQLite);
- `Delete`: a table and its keys, `DELETE FROM t WHERE key IN (VALUES ...)` with an optional
  compare-and-set;
- each with **an expected row count**, which Python knows from the opening (below);
- and at most one write of the list marked **the guard** (`guard=True`, ADR-0037's fence, §2.9):
  an `Update`, or an `Insert ... ON CONFLICT DO NOTHING`, whose count is not held by the counts'
  guard but returned to Python, and on which every other write of the list but those ADR-0037
  names unfenced (the usage rows) is conditioned.

Rules, each refused when a `Write` list is built (`ValueError`), on both databases:

- **A table at most once a write**, the chain's table last and alone in its insert. Postgres runs
  a `WITH`'s siblings on one snapshot in no promised order and refuses or silently drops a second
  change of one row in one statement; SQLite runs them in order and sees each. Writing each table
  once makes both the same. A site that changes and inserts rows of one table (§1.2's eight)
  writes them as one upsert where the rows are one key's, or, where they are rows keyed apart
  (an assignment ended and a new one made, with fresh ids), as two writes of the table only if
  trial T3 shows the two agree on both databases with the table's unique indexes in place;
  otherwise the site is an exemption at 2 (§2.8), with T3's measurement. (Narrowed by T3, ADR-0038
  point 2: two writes of one table only where every update or delete names its rows by key; a
  delete by a predicate beside an insert of its table is refused. Six of the eight are keyed;
  `request_ticket` and `withdraw_ticket` are admitted because their housekeeping delete, a
  predicate, leaves the request (§2.5).)
- **No write reads another write's table.** Nothing in the list depends on what another changed,
  but for one form: a write conditioned on **the guard**, which reads the guard's `RETURNING`
  (Postgres: `INSERT ... SELECT ... WHERE EXISTS (SELECT 1 FROM guard)`, or, for a group whose
  guard has several rows, `WHERE (SELECT count(*) FROM guard) = <its expected count>`), never
  its table. **One allowance:** the guard's own predicate may read the table of a write it
  conditions (ADR-0037's parts: the guard `Update` of `idempotency_parts` is conditioned on the
  parent's `generation` in `idempotency_keys`, and the last part's write turns that parent
  `committed`). On Postgres the guard and the write it conditions read one snapshot, and on
  SQLite the guard runs first, so the predicate reads the row as it was before either changed
  it on both. The list's builder admits that form only for the guard and only for a table a
  write conditioned on the guard changes; any other read of another write's table is refused.
  On SQLite, which runs the writes in order in process, the guard runs first and its count is
  read (ADR-0037 §2 point 5's SQLite form). At the expected count the rest runs. **Short, the
  writes the guard does not condition (the usage rows, ADR-0037 §2 point 5) still run, the
  conditioned ones are skipped, and the transaction ends in `COMMIT`, not `ROLLBACK`.** That is
  what Postgres does with the same list: the conditioned writes insert nothing, the others
  keep their rows, and `COMMIT` commits them. So a fenced claimant's usage is kept on both
  databases, and the ledger and the daily budget agree.
- **The counts guard the commit.** The statement's main query compares each write's row count
  with the one Python expects, and where one differs raises an error of its own in SQL before
  `COMMIT` runs. (Corrected by T2, ADR-0038 "Trials": the pipeline's `COMMIT` is skipped and
  the transaction is left aborted, `INERROR`, until the session's error path sends `ROLLBACK`,
  which ends it; every error path must send it before the connection goes back to the pool.)
  Mapped on the client to `ChainWriteDiverged` (a 500, logged with the site and the table, never
  a value). Under the chain's lock and the row locks the opening took, it cannot fire; it is
  there so that an invariant broken elsewhere is caught before it is committed, not after (the
  planted fault PF-11, below; PF-9 and PF-10 are wave E4's). How the error is raised without
  a function is trial T2. With a guard, a write conditioned on it is expected to have its
  count or 0, all of them together: 0 everywhere with the guard's count short is the fenced answer (ADR-0037 §2 point 6, a `409`
  or a replay, never a 500); anything else is `ChainWriteDiverged`. A write conditioned on a
  refusal's predicate (a stop, a PHI fact; batch 2b only, whose epoch mark is conditional chain content, not a refusal) is held the same
  way, and all 0 there is a refusal raised before `COMMIT` with its own prefix,
  `mendari.refused:<fact>`, never `ChainWriteDiverged` (ADR-0038 point 2).
- **Parameters are bounded.** A write's statement carries at most 32,766 parameters, the lower
  of the two databases' limits (§1.3), refused when the list is built; batch 1's instrument
  records the count beside the bytes. A site whose rows grow with the data batches across
  sessions (`purge`, 1,000 keys a session, idempotent) or is bounded by the request
  (`create_round`: 2,000 rows of 7 columns, 14,000).
- **Bytes are bounded at run time, not only in the suite** (§2.8): the list knows its
  parameters' bytes; a site over its bound (`LOCK_WRITE_BYTES`, or its listed exemption's) is
  split where it can be (a rotation's batch, one row at least) and otherwise logged and counted
  as an invariant broken (`mendari.lock.bytes_over`), which the suite fails on.

### 2.3 Rows whose effect a payload names: locked in the opening

Some sites chain what an update did: a rotation batch's `phi.rotated` counts the values it
re-sealed, which today are the rows its compare-and-set `UPDATE` returned. In the new shape the
opening reads those rows `FOR UPDATE NOWAIT` with the compare-and-set's condition; under the chain
lock and those row locks nothing else can change them before the commit, so the rows found are
the rows the write changes, Python counts them, the payload is hashed, and the write's expected
count (§2.2) holds the two equal. The same for any site whose `RETURNING` decided a payload, a
branch or a later statement. Since those rows are locked, the write needs no compare-and-set on
their old values: a rotation sends each row's key and new value only, not the old sealed value
beside it, which halves its bytes.

### 2.4 Rows read back to be hashed

The registry chains the SHA-256 of each row as it is stored (§1.3). In the new shape the row is
projected in Python: an insert's row is the values it inserts with the columns' defaults; an
update's is the row the opening read (`SELECT *`, locked) with the update applied. Its hash is
taken from that projection, before the write.

That holds only if the projection is the row the database gives back, type for type, on both
databases. A property test per row kind (`ROWS`: 16 kinds) writes rows of every shape the code
writes (nulls, integers, text with every class of character, the timestamps the code stamps)
and holds `_row_sha(projection) == _row_sha(SELECT * after the commit)` on SQLite and on Postgres,
and `verify` passing. A kind the test cannot hold equal keeps today's read-back as a named
exemption of two statements (§2.8), with the test that shows why. Byte-valued columns
(`hub_archives.data`) are never hashed as rows: the archive is named by its SHA-256.

### 2.5 Sessions that chain nothing leave the lock

An exclusive session that chains no event and whose only need of the lock is to be alone with
its own rows takes **an unchained transaction** instead, with what gives it that: a row lock on
the parent (`SELECT ... FOR UPDATE` on an upload's row before its parts; a job's row before its
slice), a unique key (a nonce spent by `INSERT ... ON CONFLICT DO NOTHING RETURNING`, the
conflict being the refusal), or a conditional update (a claim's predicate,
`WHERE id = ? AND claim = ?`). Its row locks are taken in one order (parent, then children). It
never takes the chain's lock, so no cycle can join a row lock to the advisory lock. A
maintenance delete that runs inside a request today (the nonces' housekeeping) runs in its own
unchained statement after the request's work.

**What an unchained transaction is** (new, `Backend.unchained()`): these sessions run several
statements that must commit together (`add_part`'s delete and insert, `_keep`'s usage and job
row, `record_checkpoint`'s upsert, read and update), and ADR-0036's sessions fit none of them:
a counter's plain session on SQLite commits each write as it runs, `atomic()` is a counter's
session on Postgres, and the `counters` pool is two connections sized for one-row counters, with
a short wait that a decision's budget check reads as "not counted, so not called": a 32 MiB
blob or a job's growing `lines` there would starve every organization's counters. So:

- **SQLite:** one `BEGIN IMMEDIATE` transaction, as `atomic()` is there.
- **Postgres:** one `READ COMMITTED` transaction with the deployment's bounds, no advisory lock,
  on **a fourth pool, `unchained`** (`Bounds.unchained`, `MENDARI_DB_UNCHAINED`, default 2, 1
  to 100, `min_size` 0, so it holds no connection while no upload, job or checkpoint runs), its
  wait for a connection the connection's bound (`connect_s`): none of its users is on a
  decision's path. Its users: §2.5's sites, the blob writes before the lock (§2.6) and the
  nonces' housekeeping. The connection budget becomes readers + writers + counters + unchained,
  4 + 2 + 2 + 2 = 10 a store at most, 20 with the registry, times the instances; batch 8's
  computed limit and `docs/` take that sum. ADR-0038 amends ADR-0036's scope by name: `counters`
  stays for one-row counters only.
- **ADR-0037's reservation, takeover and release take `counters`,** not `unchained`: each is one
  statement on one row, alone in its transaction and sent with its commit (autocommit), which
  is what `counters` is sized for, and its wait for a connection is the counter's
  (`counter_connect_s`, the lock's bound at most), the same as the budget checks beside it on a
  request's path. `unchained` stays for the multi-statement transactions above. The budget of
  10 a store (20 with the registry) does not yet count the reservations' load on `counters`:
  **ADR-0037's phase 2 sizes `counters` starting from this budget**, with batch 8's computed
  limit, and raises `Bounds.counters`' default there if its measurement asks. ADR-0037 names
  the pool in the same words (its §2 point 4).

**Which sites.** §1.2's twelve sites that chain nothing, but two that stay exclusive:

- `purge`, which orders blobs against `_insert` (§2.6);
- `capability_since`, whose invariant (a version's `since` never goes back, for one
  environment) needs a serializer and has nothing a row lock can hold: `capability_versions`
  has no unique key that captures "the latest for an environment", and the row to insert does
  not exist yet. It runs once a version change of a process, so its cost under the lock is
  negligible; it stays exclusive and converts as §2.1 (its read in the opening, its insert the
  write). A per-environment advisory lock on another key was the alternative; it adds a lock
  for no measurable gain.

So ten leave: `add_part`, `begin_upload`, `finish_upload`, `OrgPins.write`, `rotate_phi`,
`record_checkpoint` (the day's `checkpoint_statements` row: `INSERT ... ON CONFLICT DO NOTHING`,
then that row read `FOR UPDATE`, then the update where the key differs, as today), `_fail`,
`_keep`, `_release`, `advance`. Each is checked by reading its callers for a reader that assumes
the chain's order (a read under the lock that would see a half-done change otherwise); one that
has such a reader stays exclusive and converts as in §2.1. A table one of them writes that a
chained site writes as well (`store_jobs`, written by `_finish` and `create`; `usage_ledger`, by
`_keep`) is in invariant W's inventory (§2.7) with how W holds for it.

**Rollout across releases.** Today these sites are safe only because the chain's lock
serialises them: `add_part` reads `SUM(LENGTH(data))` and then deletes and inserts with nothing
else held, and `_keep` reads the claim and then runs `UPDATE store_jobs ... WHERE id = ?` with no
claim predicate. No mark rises, so a release that drops the lock runs beside the one before it
during a rolling deploy of the hosted service, and the two would exclude nothing from each
other: two parts of one upload both admitted past its declared size, or an old `_keep` keeping a
slice after a new `_release` gave the claim back. So it takes two releases:

1. **Release N** (batch 3) adds the row locks, the claim and size predicates, and the
   unchained transaction's shape, and keeps the sessions exclusive: still under the advisory
   lock, so an older release beside it is excluded as before, and N's own predicates are
   exercised under the lock. **Every new row lock N takes while it holds the chain's lock is
   `FOR UPDATE NOWAIT`** (a held row is `StoreBusy("row")`, tried again by `retried`, as
   category (b) of §2.7). While N and N+1 run side by side, N+1's unchained `add_part` and
   `_keep` hold those rows across client round trips (an upload part's bytes on the wire among
   them); a waiting lock there would stall every chained write behind N's session for up to
   the lock's bound, breaking invariant W for the overlap. With `NOWAIT`, N's session gives the
   lock back at once and tries again. N+1, which holds no chain lock, takes its row locks
   waiting (bounded by the transaction's `lock_timeout`), so it waits for N's short sessions
   and never the reverse.
2. **Release N+1** (batch 3b, a one-line change of each site's session) drops the advisory lock.
   N+1 runs beside N only, whose sessions hold the row locks and predicates N+1 relies on; the
   hosted service's deploys roll one release over the one before, and a site stops its engine
   before it migrates (ADR-0028). A release older than N beside N+1 is the one case not
   excluded: the runbook's upgrade notes say that an install skips no release across N to N+1
   while it serves, and N+1's notes repeat it.

The older-releases job gains a side-by-side case for it: N and N+1 (in the test, the tree at
batch 3 and at 3b) running `add_part` on one upload and `_keep` against `_release` on one job at
once, on Postgres, the declared size never exceeded and no slice kept after its claim was given
back. Raising a mark instead would fence N at N+1's migration; it is not taken, because a mark
fences every older writer of chained rows for a change that writes none.

### 2.6 Bytes before the lock

A content-addressed blob (`store_files`, `hub_archives`) is written before the exclusive session,
in an unchained transaction of its own (§2.5's, on the `unchained` pool), `ON CONFLICT DO
NOTHING`. The exclusive session's opening reads which of its hashes are present (keyed by the
version's own hashes); the write references them. A blob a purge removed in between (a purge is
exclusive, so it runs whole before or after the opening) is found missing by the opening: the
session rolls back, writes the missing blobs again outside the lock, and tries once more; a
second miss is `StoreBusy`. An upload's parts leave the lock altogether (§2.5). On SQLite the
blob's transaction takes `BEGIN IMMEDIATE`, the database's one write lock, which is the chain's
there: the split only shortens each hold, and W holds there by construction (§2.1).

**What a refused request leaves**, per store, since the blob now commits before the checks that
refuse it:

- **The agent store (`store_files`).** Today the byte quota (`_refuse_over_bytes`, under the
  lock) runs before the insert and a refusal rolls the bytes back; the daily upload quota is
  checked before the work too (`agent_store.py`, `refuse_before_adding`), and again under the
  lock. Now both quotas, the version's existence and the store's PHI refusals are checked **on a
  reader before the blob is written**, and the blob is written only if they pass, so a request
  refused by any of them leaves nothing, however often it is sent. The byte quota moves there
  whole: its read scans the store (§1.3), which the opening may not do (§2.1), and its exact
  form under the lock would need a running total per organization, a new table and a mark. So
  it is exact up to that organization's own uploads in flight at once. The window that matters
  runs from the reader-side check to the version's commit: it holds the blob's write, the wait
  for a writer's connection and the wait for the chain's lock (up to its 5 s), and the blob's
  `unchained` connection is given back before most of it, so **the pools do not bound it**. The
  quota can be passed by at most (k − 1) × `MENDARI_STORE_MAX_ARCHIVE_BYTES`, where k is that
  organization's upload requests inside that window at once. Nothing limits k by organization:
  it is limited by the server's concurrency, `MENDARI_THREADS` (40 a process by default) times
  the processes, on the hosted service each instance's concurrency times the instances, with
  two narrower terms where they apply: an archive sent in parts is one of at most
  `MAX_PENDING_UPLOADS` (3) an organization has under way, its upload row kept until the check
  ends (`finish_upload`), and where `MENDARI_ORG_DAILY_LIMITS` sets `store_uploads`, the
  quota's keyed check in the opening (`store_usage`, by organization and day, kept as the
  authority) admits no more versions than the day has left. At the defaults on the install, one
  organization's 40 simultaneous uploads of 32 MiB can pass its byte quota by about 1.2 GiB.
  **Chosen: state that bound, not an exact check in the opening.** The exact check needs the
  running total (a table, a mark that fences every older release for a quota on storage); the
  quota decides no automation and guards a store's size, which the daily upload quota already
  bounds where an operator sets it; and the overshoot needs an organization's own administrators
  to send tens of 32 MiB archives at one instant. The record states the bound with these terms,
  `docs/` says it beside `MENDARI_STORE_ORG_BYTES`, and the exact form is left to the first
  release that raises the engine's mark for another reason (ADR-0037's phase 2 is the next), so
  that it costs no mark of its own (§7). What is left unreferenced is then only what a race or a crash leaves (a check that
  passed before the lock and refused under it, a process that died between): at most one
  archive a request so refused, never a loop's worth. It is removed by `purge`, whose orphan
  part (blobs no version row names at all, never a withdrawn version's files, whose
  `PURGE_AFTER_DAYS` stays the operator's) is added to the scheduled retention job
  (`/api/internal/retention`, and the site's `jobs.sh`) by batch 3.
- **The registry (`hub_archives`).** Nothing purges it today; its only delete is
  `RegistryStore.delete`, a takedown, which removes the archive's bytes when no live version
  needs them. Written before the lock, a refused publish would leave its archive, and a
  republish of a deleted version would restore taken-down bytes before the opening refused it
  (an archive is tied to one id and version, `archive.verify`, so its version row, kept as a
  tombstone, is always found). So: the pre-lock write is **skipped when any `hub_versions` row
  names the archive's hash** (published, or deleted: either way the publish is refused as
  immutable), read on a reader just before, which closes the takedown case; the reader-side
  checks of the token's ownership, the key's revocation and the version's existence run before
  it too; and **a publish refused under the registry's lock removes the archive as the refused
  session's own write**, with `delete()`'s predicate: the archive goes when no version that is
  not deleted needs it. The opening reads, keyed, whether the archive is present and whether
  its version row exists and is deleted (an archive names one id and version, `archive.verify`,
  so that row, by its primary key, is the only one that can name its hash, and the predicate
  needs no new index); Python refuses, and instead of rolling back the session writes one
  `Delete` of `hub_archives` `WHERE archive_sha256 = ? AND NOT EXISTS` (that version's row
  with no `hub_deletions` row), its expected count 1 or 0 from the opening, chains nothing,
  commits, and then answers the refusal. Under the lock it is ordered against every other
  publish and every takedown:
  - **Two publishes of one archive** (both `ns/a@1`): if the refused one runs first, it removes
    the archive, and the other's opening finds it missing, rolls back, writes it again outside
    the lock and tries once more (the retry the opening gives every blob, above); if the other
    commits first, its version is live and the refused one's delete keeps the archive. No
    version commits without its archive, with no foreign key needed.
  - **A republish after a takedown** that slips past the reader-side check: the pre-lock write
    restores the taken-down bytes, the republish is refused under the lock (its version row is
    there, as a tombstone), and its delete's predicate does not count a deleted version, so it
    removes the bytes again in the same session.
  A process that dies between the blob's write and its session leaves one archive, which a new
  operator's command (batch 3, `purge-archives` beside the registry's others) lists with
  `--dry-run` and removes. **`purge-archives` is exclusive**: it finds candidates by a scan on a
  reader (a hint, §2.1), then removes them under the registry's lock in sessions of at most
  1,000 keys, each by the same keyed predicate as `delete()`, so a publish's opening sees each
  archive present or missing, never removed between its check and its commit.
  T4 runs both stores' cases: a refused publish leaves no archive; delete then republish leaves
  the archive deleted; the two races above (a refused publish against a concurrent publish of
  the same archive, either order, the committed version's archive kept; a republish slipping
  past the reader check after a takedown, the bytes removed); `purge-archives` against a
  publish of the archive it is removing, the version never left without its archive; an
  over-quota organization's refused uploads leave no bytes.

Values that are the record itself go in the write, and are an exemption of "bytes before the
lock" by name (§2.8): a decision's sealed input and notes, a rotation's re-sealed values, a
dataset's data, a written round's items. They are bounded by bytes, not by count: a rotation
batch takes rows until `ROTATE_BATCH` values or `LOCK_WRITE_BYTES` (proposed 1 MiB) of
parameters, whichever comes first, and always one row at least, so that a row over the bound is
rotated alone rather than stalling the rotation. A decision's input, a dataset's data and a
round's items are bounded by limits already enforced, from which §2.8 derives their bounds.

Everything sealed, signed or hashed that does not depend on what is read under the lock is
made before it: notes and inputs (stage 1 already). A registry's counter-signature
(`_countersign`, Ed25519) signs a version as stored, which only the opening's read gives, so it
stays under the lock, as CPU with no round trip; batch 6 measures its time there (one signature a
version listed, `decide_claim` signing each version published while its claim was pending).

### 2.7 No wait under the lock (invariant W)

**Once the chain's lock is granted, no statement of the session waits for a lock that a session
without the chain's lock holds.** Today it is broken by `usage_ledger` (§1.3), and could be by any
table both sides write. Held by three things:

1. **An inventory, built from the source and held by a test** (`tests/test_lock_tables.py`).
   Not from test runs, which miss the branches the suite does not reach (`create_round`'s usage,
   §1.2), nor from ADR-0036's table, which is prose (and wrong for `checkpoint_statements`, which
   `record_checkpoint` writes in an exclusive session today, not on readers: a correction handed
   to ADR-0036's build). The test reads `src/mendari` with `ast`: every `with` block of a
   session (`session(exclusive=True)`, `session(exclusive=False)`, `counter=True`, `atomic()`,
   `unchained()`), the SQL strings it runs (`INSERT INTO`, `UPDATE`, `DELETE FROM` and their
   table), the `Write` lists it builds, and the module helpers it calls, followed transitively
   within the package (`_add_usage`, `_append`, `record_event`, `_count_org`, ...). A write it
   cannot resolve to a table (SQL built at run time) fails the test until it is named. Each
   table written both under the lock and outside it is listed with how W holds for it:
   - (a) its rows under the lock are only ones no unchained session can write (disjoint by key,
     the reason written down, and no unique key an unchained session may be inserting at the
     same moment, since an insert waits for another's uncommitted duplicate);
   - (b) the opening locks them `FOR UPDATE NOWAIT`, so a held row ends the session at once
     (`55P03`, `StoreBusy("row")`, the lock let go, tried again by `retried`): `store_jobs`
     (`_finish` and `create` under the lock, `_keep`, `_release`, `_fail` and `advance` outside
     it once §2.5's N+1 lands);
   - (c) the write no longer touches it;
   - (d) **every write of it outside the lock is sent with its `COMMIT` in one round trip**, so
     no client, however stalled, holds its rows: the server runs the statement and the commit
     without it, never waiting on a client's stall. Several such writers of one row can be
     queued at once (organization A's concurrent unrecorded decisions through `add_usage`, on
     every instance, and `_keep`), and the write under the lock waits behind each, so the wait
     under the lock for such a row is at most **(the writers of that row that can be in flight
     at once) × the statement bound**: each holds a connection of `counters` or `unchained`
     while it runs, so at most (`Bounds.counters` + `Bounds.unchained`) × the instances, 4 × the
     instances at the defaults. It is a server's statements, never a client's stall, and it is
     what the record states; the SIGSTOP test below has a single holder and holds one
     statement's bound. This is how `usage_ledger`
     holds (D3): ADR-0029's `add_usage` (ADR-0036's counter session) sends its upsert with
     `COMMIT`, and `_keep` writes its usage in its last round trip with its `COMMIT`. And
     ADR-0037's `idempotency_keys`, `idempotency_parts` and `hub_idempotency`, when E4 adds
     them: their reservation, takeover and release are each "one unchained statement, alone in
     its transaction", sent with its commit on the `counters` pool (§2.5), and a one-write
     route's reservation insert under the lock (§2.9) waits for such statements at most, by the
     bound above. A write sent with its `COMMIT` in one
     trip cannot be retried blindly after a cut (the commit may have landed): it carries its
     transaction's id from its `BEGIN` trip and is resolved by D2's look-up.
   A table in both and in no list fails, and so does a (d) table with a write outside the lock
   whose statement and `COMMIT` are not one trip (read from the same `ast` walk and held at run
   time by the round-trip recorder).
   Batch 1's inventory, read from the source, finds four tables more written both ways
   than §1.3 names, each listed there as a known violation for batch 4 to decide (a) or
   (b): `users` (`record_user` updates a person's row outside the lock), `oauth_tokens`
   (`issue_token` deletes expired tokens outside it; `revoke_client` and
   `replace_client_keys` delete a client's under it), `smart_sessions` (written outside it;
   `end_sessions` deletes a kind under it) and `settings` (an open's marks outside it, which
   a rotation's and a record's under it can meet on one name).
2. **`usage_ledger` holds by (d)** (D3); the decision's record keeps its usage in its write.
3. **A test for each listed table** (`tests/test_no_wait_under_lock.py`, Postgres, synchronized
   on `pg_locks` and `pg_blocking_pids`, not on a sleep). For (b), it holds the row from an
   unchained session (`FOR UPDATE`, held) and shows that another organization's chained write
   finishes as it does with nothing held, and that the same organization's is refused within the
   opening's round trip, never after the lock's 5 s. For (d), it stops a child process (SIGSTOP,
   as `tests/test_bounds.py` freezes a holder) at the simulator's fail point after the
   unchained write's statement is sent: organization A's `usage_ledger` row (today, A, the
   metered stub's provider type, `decision`) through `add_usage`, and a job's through `_keep`;
   then organization B's chained writes and A's next decision's record finish within one
   statement bound. On `3646db54` the same test fails: today's `add_usage` sends its `COMMIT` in
   a trip of its own, the child stops holding the row uncommitted, and A's next record waits
   under the chain's lock for the lock's bound, with B's writes behind it.

### 2.8 Exemptions: named, bounded, few

Held in code (`core/db.py`, `LOCK_EXEMPTIONS`: a site, its bound in statements and in bytes,
and the reason), read by the ratchet and by the `Write` list at run time (§2.2): a site over 1
statement or over `LOCK_WRITE_BYTES` fails unless it is listed, and a listed site over its own
bound fails too. A bytes bound derived from a setting is computed from the setting, not from the
suite's inputs, which are small: each listed site gets a test that sends the largest input its
limits admit and holds the bytes under its bound. Expected at the end:

| Exemption | Bound | Why it cannot be one statement |
|---|---|---|
| A store's open that makes or migrates its schema | the DDL script and the mark: 1 script a stage, as today's `run_ddl` sends it; the stages counted (expected 3 to 4) | DDL; run by a named step only (ADR-0028), with the old engine stopped at a site |
| A row kind whose projection the parity test cannot hold equal (§2.4), if any | 2 | the hash needs the row as stored |
| A site that must change and insert rows of one table and cannot upsert (§2.2), if any (`assign` the likeliest; §1.2's eight are candidates until T3 answers) | 2 | the rule of §2.2 (a table once a write), which keeps SQLite and Postgres alike |
| `_Decisions.record`, in bytes (statements: 1) | `max_body_bytes()` × the sealing's expansion (measured in batch 1, by PHI mode, `tests/test_record_bytes.py`, as bytes written per byte of the request's body, the worst of three alphabets: `off` 3.0, `hash` 0.0, `encrypt` 4.0; ASCII text alone gives 1.0 and 1.33, but canonical JSON keeps each character past ASCII as a `\uXXXX` escape, six bytes for a two-byte `é` and twelve for a four-byte emoji, so an accented or non-Latin message keeps about three times its body) + the notes' bound, for the whole list a request makes (a CDS hook's up to 50 decisions share one body) | the record itself: its sealed input is what is chained. The hold is the bound's bytes on the wire: at the default 4 MiB **before sealing** that is about 0.34 s at 100 Mbit/s and 34 ms at 1 Gbit/s, and under the lock it is those figures × the sealing's expansion (batch 1's measurement, by PHI mode) plus the notes' bound; the record states the hold from the sealed bound, not from the 4 MiB: under `off`, 4 MiB × 3.0 = 12 MiB, about 1.0 s at 100 Mbit/s and 0.10 s at 1 Gbit/s; under `encrypt`, 4 MiB × 4.0 = 16 MiB, about 1.34 s at 100 Mbit/s and 0.13 s at 1 Gbit/s (ASCII text alone: 4 and 5.3 MiB). Batch 2 or 5 decides whether that hold stands or the record bounds the canonical size itself where it is built |
| `AgentStore.add_dataset`, in bytes (statements: 1) | the request's body limit (the dataset's upload) × the sealing's expansion | `store_datasets.data` is the dataset as kept, keyed by its id and not content-addressed; moving it before the lock would leave rows named by no event. Batch 5 measures its hold |
| `WrittenStore.create_round`, in bytes (statements: 1) | `MAX_ITEMS` (2,000) × the largest item a round keeps. Measured in batch 1 (`tests/test_record_bytes.py`): a text is at most `MAX_OUTPUT_CHARS` (8,000) characters (an agent's answer past its output's `max_chars` is refused), which at worst (characters past the BMP, twelve bytes of canonical JSON each) is 96,169 bytes an item under `off` and 128,238 sealed under `encrypt`: 192 MB and 256 MB for 2,000 items, about 20 s on the wire at 100 Mbit/s. An item's context (the case's `context_fields`) has **no largest size the source enforces**: batch 5 adds one at the round's creation (refused, as `MAX_ITEMS` is), and lowers the bound on the texts' bytes (fewer items a round, or a bytes limit on the round) since 256 MB is no hold to grant | the round's items are named by its chained event; 14,000 parameters, under §2.2's bound |
| A rotation batch, in bytes (statements: 1) | a part is at most `LOCK_WRITE_BYTES` of new values, counted as sent (a row's key and its new values), one row at least (§2.6); a single row over it is that row's own size, which the record bounds by the largest value the store accepts. As built (batch 4): `_Rotation._apply_inputs` and `_Rotation._rotate_datasets` are listed with `_reseal_bytes` (`_record_bytes` and `RESEAL_SPARE_BYTES` for the part's event and marks), the two whose values can pass the bound; a note (a review's at most 2,000 characters, a held text at most 128,238 bytes sealed), a connection's token (4,096 characters) and a written item (128,238 bytes) are far under it, so their sites are not listed | the value re-sealed is what is kept |

An open of a current schema is not exempt: its mark and catalog reads are one read in its
opening, then `COMMIT` (0 statements). The ratchet's key splits the two (`[open]` and
`[open: schema]`), so a cold start of a current schema, which every new instance of the hosted
service makes, is held to 0.

### 2.9 Room for E4

ADR-0037 (the retry contract, approved) fixes E4's mechanisms; this plan adopts them and says
how its one-write form carries each, so that the two records compose whichever is built first.
E3 builds and tests each seam without E4's tables.

- **The stops are facts of the opening read** (ADR-0037 §1 points 1 and 2, stage 1's
  two-round-trip form). D1 keeps that form, so ADR-0037's one-round-trip form (point 4, every
  row `WHERE NOT EXISTS (covering stop)`) is not used. The stops' subqueries ride in the
  pipelined opening as ADR-0037 writes them: with `literal()` and its typed validators
  (`tests/test_write_literals.py`) where they are built that way, or as parameters at a site E3
  converts after ADR-0037's phase 1 is on `main`, the validators still run on the values. A
  stop found is Python over the opening's rows, per prepared item, before anything is laid
  out: `StopsMoved`, the look-up of the write's own earlier commit first, the rebuild outside
  the lock, as ADR-0037 §1 point 2 says. A group pre-hashed as one chain takes a member with a
  stop out before hashing (point 4). E3 adds the seam (`Prepared.conditions`, evaluated by
  `_write`) with no condition of its own in the product; a test adds one from test code and
  holds that it refuses, admits and splits a list of two without a statement more under the
  lock.
- **`propose_action`** reads its stops as scalar subqueries of its first statement, `_decision`'s
  `SELECT` (ADR-0037 §1 point 5); batch 4 moves that statement, stops and all, into its opening,
  as ADR-0037 foresees ("as E3 reduces that session to one write, the stops become facts of its
  opening read").
- **The reservation's fence is the guard of §2.2** (ADR-0037 §2 point 5). The chained write
  that carries the effect sets the key's row `committed` `WHERE` the generation is the
  claimant's and the state `reserved` or `partial`: that `Update` is the list's guard, and every
  other write of the list but the usage rows (unfenced, ADR-0037 says why) is inserted only
  `WHERE EXISTS` its `RETURNING`. A fenced claimant's statement writes nothing chained, its
  `COMMIT` commits nothing chained, the guard's count reaches Python, and it is answered as
  ADR-0037 §2 point 6 says (a `409` or a replay, never `ChainWriteDiverged`). A group's guard
  covers the whole statement: one fenced member, nothing written, the group re-formed and
  hashed again. On SQLite the guard runs first and its count decides (§2.2).
- **A one-write route's reservation** (a hold, a lift, a review, ...; ADR-0037 §2 point 4) is an
  `Insert ... ON CONFLICT DO NOTHING` in the same write, and the list's guard: its count 0 means
  another request holds the key, answered as point 6 says. It may wait under the lock for an
  unchained reservation of the same key (on `counters`, §2.5), sent with its commit in one
  trip: (d)'s bound at most, the writers of that key's row in flight times the statement bound
  (§2.7), and the inventory lists the E4 tables so when they arrive.
- **The ratchet.** ADR-0037's additions (the reservation's insert, the stops) go inside a
  converted site's one write and opening, so a converted site stays at 1; at a site not yet
  converted, ADR-0037's rises are recorded with its reason (the invariants, above).

Nothing here moves today's hold read into the lock: that would change which decisions automate
(the four windows E2's simulator found), which is E4's change with its own record.

**Order with ADR-0037's phases.** ADR-0037's phase 1 is mark-neutral and may ship first; it adds
the stops' literal validators and rewrites `propose_action`'s first statement. E3's batch 2
keeps stage 1's literal path working (§2.1), so phase 1 needs no rework whether it lands before
or after batch 2. Phase 1 merges before batch 4, which converts `_review` and `_governance` (the
hold, the lift, the revocations, `propose_action`) with the stops already in them; if phase 1 is
late, batch 4 converts its other modules first and those sites last. Whichever of the two
merges second re-finds the simulator's seeds (`tests/sim/seeds.json`) on top of the first: one
owner, the later pull request. ADR-0037's phase 2 waits for ADR-0036 (its own rule) and raises
the marks (`mendari-engine/4`, `mendari-registry/3`); E3's invariants are stated against the
marks current at each batch.

### 2.10 Under row-level security (E7)

E7 forces row-level security on every table that holds an organization's data and takes table
ownership from the application's role. What the write must already be so that E7 does not
rewrite it:

- **The organization a transaction acts for is set in its opening** (`set_config('mendari.org',
  $1, true)`, a parameterised statement in the opening's pipeline: no round trip added).
- **The chain's head is read across organizations,** which a policy on `audit_events` would hide.
  Recommended (D4): E7 keeps each chain's head in a table of one row a chain (`chain_heads`: the
  table, `seq`, `hash`, `created_at`), which holds no organization's data and is exempt by name,
  updated by the write with the previous hash as its compare-and-set (an expected count of 1), so
  that a fork is refused twice over. It is a table, so a new mark: E7's, not E3's. E3 builds the
  head read and its update through one function each (`head_read`, `keep_head` already) so that
  E7 changes only those.
- **A request's transaction writes one organization's rows**; a session that writes another's
  or none (an operator's: a rotation, a purge, an open, the first administrator) is named, and
  E7 decides how it is admitted (a role of its own, or the deployment's kinds). The inventory of
  §2.7 records each site's scope (one organization, the deployment, several) so that E7 starts
  from a list, and group commit's batches, if they come, are within one organization.
- **Trial T5** runs it before E7 is designed: a database with forced policies on `audit_events`,
  `decisions` and `usage_ledger`, the application as a non-owner role, `chain_heads`, and the
  decision's write and two converted sites: the statements and round trips unchanged, the head
  right with two organizations writing, and what the policies cost the write's plan (ms at
  0 ms).

### 2.11 Round trips outside the lock

A signed-in decision makes 19 round trips in 5 sessions (`round_trips.json`); a session of one
read costs the pool's check, `BEGIN`, the read and `COMMIT`. Statement 4 asks for a ceiling on a
decision's round trips in all, and ADR-0033 left "fewer reads a decision" to E3. Two changes,
each measured before it is kept:

- **A reading session whose statements are known before it opens is one round trip** (D5): its
  whole transaction in one pipeline (`BEGIN`, its bounds, its reads, `COMMIT`): the key's
  look-up, the hold's read, a decision's other reads. Its `COMMIT` commits nothing, so a cut
  anywhere in it is a read to make again. **A session that writes is not pipelined with its
  `COMMIT` on D5's account**: the counters keep their trips. `consume_call` counts the
  organization's quota (`_count_org`) and then the daily budget (`_count_call`), and raises
  inside `atomic()` when the second refuses, so that the first is undone: "both or neither",
  which ADR-0036's acceptance test 2 holds. With `COMMIT` in the same pipeline the first count
  would commit before Python saw the refusal. The one writing session sent with its `COMMIT` is
  (d)'s (§2.7), which needs no result between its statement and its commit, and resolves a cut
  by D2's look-up, never by `retried`.
- **The pool's check only after idle** (trial T7): `_checked` sends its empty statement only
  for a connection idle longer than `CHECK_AFTER_IDLE_S` (proposed 1 s), and **only for a
  session whose first round trip commits nothing**: an exclusive session's opening, a counter's
  or an unchained transaction's `BEGIN` trip, a reading session pipelined whole (its `COMMIT`
  commits nothing). There, a connection found dead fails before anything that commits was
  sent, so it is `StoreBusy` and tried again (`retried`), as a dead connection is today when
  the check finds it. A connection about to send a write with its commit in its first trip (an
  autocommit statement, ADR-0037's reservation) is always checked. Neon closes idle compute,
  which is why the check exists: T7 runs it through the hosted pooler with the compute
  suspended, and cuts a writing session's connection between its send and its answer to show
  it resolved by the look-up and never counted twice.

The ceiling is then the figure each scenario of `round_trips.json` is lowered to, held exactly
as now. No figure is predicted: the counters keep their trips, and how many of a signed-in
decision's 5 sessions read only is batch 2's measurement. A scenario with a metered provider
(a stub that reports usage, so that the record writes `usage_ledger` and an unrecorded
decision's fallback runs) is added to `round_trips.json` and to `scripts/bench_chain.py` in
batch 1: the demo's agent is local and writes no usage (`add_usage` returns at once with no
calls), so neither sees the usage path today.

## 3. Decisions the review is asked to make

- **D1. The write keeps one round trip under the lock.** Statement 4's words ("no lock is held
  across a round trip") are met only by a write that hashes in SQL or a function (ADR-0033
  point 4). Measured there as served, the function recorded 0.9 to 1.2 times stage 1's form, and
  it is DDL: a new mark that fences every earlier release and cannot be taken back without a
  restore. Proposed: keep the form; the standard's row 4 says what is met (one statement and one
  round trip held, every site, but the exemptions of §2.8) and keeps "a write in no round trip
  held" in its "Still to hold", behind group commit's trigger. The alternatives are trials T6
  (the hash in SQL in one statement), T8 (a sequencer with two writers that commit out of order)
  and T9 (100,000 events hashed both ways over the stored bytes), the three E3's charter asks to
  be tried first; D1 is decided in the record only with their figures, not before.
- **D2. The cut look-up for every session that writes with `COMMIT`.** ADR-0033 left other
  exclusive sessions answering a cut `COMMIT` with the driver's error. Every converted session
  has its transaction's id from its opening, so the look-up costs nothing new: proposed for all,
  with the planted fault PF-7 run against a converted site. The same for every unchained write
  sent with its `COMMIT` in one trip (W's (d): `add_usage`, `_keep`'s last trip, ADR-0037's
  reservation statements where they are sent in a transaction), which reads its id in its
  `BEGIN` trip.
- **D3. Usage stays in the chained write; its writers outside the lock commit in the same trip**
  (W's (d), §2.7). The record keeps upserting its usage in its one statement, as today, and
  `save_report` and `create_round` theirs in their writes, so every failure path of a decision
  stays today's, each with its test: a record refused, or given up after `RECORD_FIRST_S`, rolls
  its usage back with it, and ADR-0029's `add_usage` writes it once after; a cut `COMMIT` is
  resolved by the look-up, which says whether the usage committed with the record; `retried`
  carries it once a committed write. What changes is the other side: no session outside the
  lock can hold a `usage_ledger` row longer than its statement's server time (a record waits
  at most (d)'s bound, the row's writers in flight times the statement bound, §2.7), because
  `add_usage` (ADR-0036's counter session) sends its upsert with its `COMMIT` in one trip, and
  `_keep` (§2.5) its usage in its last trip with its `COMMIT`. A cut of either is resolved by
  the look-up, never retried blindly, so nothing is counted twice; a busy one (`StoreBusy`, the
  counters' pool or the row) is `calls_unkept` on the decision's log line and metric, as
  ADR-0029 reports it today. It adds no round trip and no commit (it saves the counter's
  separate `COMMIT` trip), changes no table, no decision and ADR-0036's pool by nothing but the
  shape of one session, and closes what ADR-0036's correction (a) left here. ADR-0037's "usage
  rows are not fenced" holds: they are a write of the list the guard does not condition (§2.9).
  Alternatives, rejected:
  - usage written before the record in an unchained transaction of its own (the first draft):
    a second commit per paid decision, a failure path to invent (a busy or cut usage write
    before a record), and a session on the two-connection `counters` pool per decision, which
    ADR-0036 did not size for;
  - the usage upsert first in the record's opening, before the advisory lock: the row wait then
    comes before the chain's lock, but it holds a connection of the two-connection `writers`
    pool while it waits, so one organization's held row starves every organization's chained
    writes of connections, and an organization's decisions serialize on their row through the
    whole of the chain lock's wait;
  - an append-only ledger (a row a decision, no hot row, summed on read): a new table and a mark;
  - the row locked `NOWAIT` in the opening: a row not yet made cannot be locked, so a concurrent
    first insert of the day still waits, and a held row refuses a decision that was paid for.
- **D4. The head in `chain_heads` under E7** (§2.10), decided in E7's record from T5.
- **D5. A reading session's statements known before it opens go in one round trip.** Outside
  the lock too: a reading session whose statements are known before it opens sends `BEGIN`, its
  bounds, its statements and `COMMIT` in one pipeline (§2.11). Writing sessions keep their trips
  (the counters' "both or neither" depends on a result between them), but (d)'s.

## 4. Trials, before the record is written

Throwaway, kept with this plan's working notes (`notes/plans/`), not in `src/` or `tests/`; each on
`mendari-pg-test`, straight and through `mendari-pgbouncer-test` (transaction mode), with the
load it was taken at. Each answers one question the design rests on, and says what is done if
it fails.

| # | Question | Done if it fails |
|---|---|---|
| T1 | The opening as a pipeline (`BEGIN`, `SET LOCAL`s, `arrived`, the lock, `granted` with `xid` and `pid`, 1 to 6 parameterised reads including `FOR UPDATE NOWAIT`, `read`, one Sync) is one round trip on the wire (the delay proxy), takes the lock first, gives each read's rows, and through PgBouncer keeps one server connection from `BEGIN` to `COMMIT`; a lock that times out or a `55P03` aborts the rest and the connection is clean after; with the lock held by another session for 400 ms, `granted - arrived` reads the wait (400 ms, not about 0) | Reads as literals composed by psycopg (`sql.Literal`) in the simple-query opening; the plan's injection argument is then the composer's, reviewed |
| T2 | A count guard in plain SQL, no function: the error class and message psycopg reports, that `COMMIT` after it rolls back in the same pipeline, and on SQLite the same check in process | The guard is dropped and the counts are checked after the commit, logged as an invariant broken (weaker: said in the record) |
| T3 | `Update` and `Delete` in one `WITH` beside inserts and the chained insert: rows equal to today's per site on both databases; what Postgres does with one row changed twice in one `WITH` (an error, or one change silently kept) shown, so the rule of §2.2 rests on a measurement; for each of §1.2's eight same-table sites, whether its two writes (rows keyed apart, the table's unique indexes in place) agree on both databases; and the guard's form (§2.2, §2.9): a guarded insert writes nothing when the guard's update finds no row, on both | The site keeps 2 statements, exempt with the measurement |
| T4 | Bytes before the lock: 100 version uploads of 1 to 32 MiB with a purge every second, straight and through PgBouncer: no version references a missing blob, retries counted, the lock's hold for each upload (server stamps) against today's; the counters' and the readers' p99 during the uploads against without them (the `unchained` pool keeps them apart); an over-quota organization's refused uploads leave no bytes; a refused publish leaves no archive; a deleted version republished leaves its archive deleted; a refused publish against a concurrent publish of one archive in both orders, a republish slipping past the reader check after a takedown, and `purge-archives` against a publish (§2.6): no version without its archive, no taken-down bytes left | Blobs stay in the write, exempt, bounded by `LOCK_WRITE_BYTES` and split across sessions where the store allows |
| T5 | Forced row-level security with a non-owner role (§2.10) | E7's record decides with the figures; E3's shape is unchanged either way |
| T6 | (For D1) the decision's write with the head read and hashed in SQL in one statement, no function, against stage 1's form, as served and with a reader each caller | D1 stands |
| T7 | (For §2.11) the check after idle, straight, through PgBouncer and (the owner's) the hosted pooler with its compute suspended; a writing session (W's (d)) whose connection is cut between its send and its answer, resolved by the look-up and counted once | The check stays on every checkout |
| T8 | (E3's charter, `notes/engineering.md`; ADR-0033 hands it here) one statement against a sequencer: two writers that take `seq` from a sequence without the chain's lock and commit out of order, and the chain's head and `prev_hash` read after; what a reader and `verify` see in the gap, and what ordering the hash then needs (a second pass, or a lock after all), as served and through PgBouncer | D1 stands, with the measurement: the record says why a sequencer does not replace the lock |
| T9 | (E3's charter) 100,000 generated events, every kind and payload shape the code chains, hashed both ways over the stored bytes: in Python as today, and in SQL as T6's statement would, both read back from both databases, every hash equal | T6's form is refused for the record: a hash in SQL that differs from Python's on one event cannot chain |

## 5. Batches

Each batch is one pull request, test first, from main, with two independent reviews of what was
built before it merges. Each batch's new tests are seen to fail on the tree before it (named
below where the failure is not obvious). Batch 3 needs ADR-0036's pool merged first. Batches 4,
5 and 6 touch disjoint modules and are built side by side in worktrees, after batch 3 (which
touches the agent store and the registry's publish), but they share files: each rewrites
`lock_ratchet.json` and `round_trips.json` from a whole-suite Postgres run and re-finds seeds in
`tests/sim/seeds.json`. So they **merge one after another, in the order 4, 5, 6**, each rebased
on the one before and its baselines and seeds made again on top of it (about 9 minutes of
Postgres run and the seed search a rebase, §6). Batch 4's `_review` and `_governance` sites wait
for ADR-0037's phase 1 (§2.9). Each ends with the ratchet and round trips lowered from a run,
the whole suite on SQLite and Postgres, the browser suite, the older releases, and the demo's
evaluation at 326.

### Batch 0: the record and its trials

ADR-0038 from this plan and the review's answers, with T1 to T9 (T7's hosted part the owner's,
§7). It names ADR-0037 and states the order of §2.9; ADR-0037 gains a line naming ADR-0038 when
it is next edited. No code in `src/`.

### Batch 1: instruments (no behaviour change)

- The ratchet records each statement's verb and table, the parameters' count and bytes sent
  under the lock, the rows each statement under the lock returned and the opening's
  `read - granted` (`tests/support/round_trips.py`, replacing `notes/plans/e3-shapes/`; until
  batch 2's openings stamp `read`, the opening's round trip less the lock's wait, an upper
  bound reported as one), and
  keeps per site the most of each statement shape any session ran, not only its longest
  session; holds bytes and rows to second and third baselines per site; splits `[open]` from
  `[open: schema]`.
- The metered provider stub, its scenario in `round_trips.json` and in `scripts/bench_chain.py`
  (§2.11), and the sealing's expansion by PHI mode measured for §2.8's bounds.
- `LOCK_EXEMPTIONS` in `core/db.py`, empty; the ratchet's check reads it (from batch 7, every
  site not listed is held to 1).
- The inventory of invariant W (`tests/test_lock_tables.py`), built from the source (§2.7),
  listing today's violations as known (each with the batch that removes it), so that it fails
  on a new one from the start.
- **Acceptance:** `tests/test_lock_ratchet.py` gains cases for the verb, the bytes, the rows and
  the open's split; a run of the whole suite on Postgres writes the baselines and changes no
  figure of the statements'; the inventory fails on a planted table written both ways, and it
  lists `create_round`'s `usage_ledger` write, which no test run reaches (its seen-to-fail case:
  an inventory read from a run would miss it).

### Batch 2: the machinery

- The opening as a pipeline with parameterised reads (`Backend.session(..., reads=[...])`,
  `db.opened` a list), from T1, with `arrived` before the lock and `read` after the reads
  (§2.1); stage 1's literal path kept.
- `Write` (`Insert`, `Update`, `Delete`, expected counts, the guard write, the parameters'
  bound, the rules of §2.2), `commit_with` taking it on both databases, the counts' guard from
  T2; the writer pin fed from the list for every kind (`tests/support/writer_pin.py`, as stage 1
  feeds it for inserts).
- `Backend.unchained()` and the `unchained` pool (§2.5), its connection counted in readiness's
  pools and in `close()`.
- A staged append: `_append_many` and the registry's `record_event` lay out their events in the
  session (`db.staged`) where the session is a converted one, and the write chains them all in one
  insert, in the order staged; an unconverted session appends as today. The kept head (ADR-0033)
  is the one source of the head for both.
- `FOR UPDATE NOWAIT`'s refusal as `StoreBusy("row")`; the look-up (D2) for every `commit_with`.
- **Deferred from batch 2, as built (2026-12-08):** (1) readiness counting the `unchained`
  pool: readiness counts none of the pools today (`counters`' neither, ADR-0036), and the
  budget `Bounds.connections` states is held by `close()` and the pools' tests; readiness's
  account of all four, against `Bounds.connections`, goes to **batch 8** (connections), where
  the budget is measured under load. (2) the run-time byte bound of §2.2 (`LOCK_WRITE_BYTES`,
  split or counted as `mendari.lock.bytes_over`): batch 2 converts no product site, so no list
  under the lock carries a site's bytes yet, and a site's bound is its `LOCK_EXEMPTIONS` entry
  or `LOCK_WRITE_BYTES`, which only a converted site names; it goes to **batch 3** (the bytes
  before the lock, with `_insert`'s and `publish`'s bytes baselines), before batch 4's
  rotation split relies on it. Batch 2 bounds the parameters' count only, when the list is
  built.
- **Acceptance:** `tests/test_opening_reads.py` (one round trip on the wire for 1 to 6 reads,
  straight and pooled; the lock before the reads, read from `pg_locks` by a watcher; a refused
  lock or row leaves the connection clean and the pool whole); `tests/test_write_kinds.py`
  (property: each kind's rows equal one statement a row on both databases; a table twice refused;
  the guard aborts with nothing kept: planted fault PF-11, a count the opening got wrong, caught);
  PF-7 run on a converted test site; the writer pin's test of a `WITH` holding updates and
  deletes; the guard: a guarded list whose guard finds no row writes nothing it conditions and
  answers the fenced case, never `ChainWriteDiverged`, on both databases, **and keeps the
  writes it does not condition: a fenced claimant's usage row is in `usage_ledger` after, on
  SQLite (the short count runs them and commits, §2.2) as on Postgres**, and one over 32,766
  parameters is refused when built; the guard's allowance (§2.2): a guard whose predicate reads
  the table of a write it conditions is admitted and reads the row as before either write,
  on both, and any other read of another write's table is refused when built; the lock's wait: with the lock held 400 ms by a watcher, `_lock_timed`'s
  server figure reads the wait (on today's single-message opening it does too; on a pipeline
  stamped after the lock it would read about 0, which the test plants and catches).
  No product site converted yet: the ratchet's figures unchanged.

### Batch 3: out of the write's waits, and the bytes before the lock (release N)

- §2.5's ten sites gain their row locks, claim and size predicates and the unchained
  transaction's shape, still exclusive (release N of §2.5's rollout), every new row lock taken
  under the chain's lock `FOR UPDATE NOWAIT`.
- `add_usage` sends its upsert with its `COMMIT` in one trip, and resolves a cut by the
  look-up (D3, W's (d)); `_keep`'s usage in its last trip.
- Blobs before the lock (§2.6) for `AgentStore._insert` and `RegistryStore.publish`, with the
  checks before them; the registry's removal of a refused publish's archive, under its lock as
  the refused session's own write with `delete()`'s predicate, and its operator's command,
  `purge-archives`, exclusive; `purge`'s orphan part in the scheduled retention job; the byte
  quota's overshoot bound (§2.6) in `docs/` beside `MENDARI_STORE_ORG_BYTES`.
- **Acceptance:** `tests/test_no_wait_under_lock.py` for every table the inventory lists
  (`usage_ledger` under (d), with the SIGSTOP case of §2.7 seen to fail on `3646db54`;
  `store_jobs` under (b)); a decision whose record is refused, retried or cut counts its usage
  once, and an unrecorded one's `add_usage` cut after its send is counted once by the look-up (a
  test per path, on both databases); T4's cases as permanent tests (a purge between the blob and
  the version, the version written, the chain verified; an over-quota organization's refused
  uploads leave no bytes; a refused publish leaves no archive; a deleted version republished
  leaves its archive deleted; a refused publish against a concurrent publish of the same
  archive, forced in both orders (synchronized on `pg_locks`), the committed version's archive
  present after and the other's opening retried once; a republish that passes the reader check
  after a takedown, its bytes removed by its own refused session; `purge-archives` against a
  publish of the archive it removes, no version without its archive); `add_part` run by two
  threads on one upload never exceeds the declared size; release N's row locks under the
  chain's lock refuse a held row at once (`StoreBusy("row")`, retried), never wait for it; the bytes baseline of `_insert` and `publish` at the size of their rows alone.
- **As built (2026-12-08):** (1) T4's two-publish races and the purges between a blob and its
  version are forced where the code runs them, each store's write before the lock wrapped to
  run the other side there on one thread (`tests/test_bytes_before_lock.py`), not synchronized
  on `pg_locks`: what each session reads is what the other left, on both databases, with no
  second connection to time. (2) An `add_usage` whose cut finds its transaction aborted is
  `StoreBusy` and counted nowhere, never sent again blindly; `Decision._unrecorded` says its
  calls as not counted, and a later send counts it once (`tests/test_usage_counted_once.py`).
  (3) The run-time byte bound (`_bytes_held`, `mendari.lock.bytes_over`) holds every list sent
  with a converted session's `COMMIT`; `add_dataset` and `create_round`, not converted until
  batch 5, are held by the ratchet's baselines and by `tests/test_lock_exemption_bounds.py`, which
  sends each listed site the largest input its limits admit. That test found `add_part`'s bound
  one key short (a part of the whole body and its upload's id and number): its bound is the
  body and `PART_KEY_BYTES`. The record's texts were measured once each, not twice:
  `RECORD_BESIDE_INPUT_BYTES` is 1,548,288 (1,029,308 measured for eight texts of 8,000
  characters past the BMP, sealed). (4) For batch 3b: `begin_upload`'s count of an
  organization's pending uploads is a predicate over rows no lock holds (a phantom); out of the
  chain's lock, two at once can both see two pending and both begin. It needs the organization's
  usage row locked first (one order: the organization, then its uploads), as `add_part` locks
  its upload's. (5) `JobStore._keep`, converted, sends a job's whole ledger again with each
  slice (about 400 bytes a case, 2 MB at `MAX_CASES`): it is listed in `LOCK_EXEMPTIONS` with
  `JOB_BYTES` (5,000 cases of 2 KiB and a header) until batch 3b takes it out of the lock, and a
  job of `MAX_CASES` is held to it (`tests/test_lock_exemption_bounds.py`). (6) The review's
  nits: `purge_archives` keys each archive through the one version row its manifest names
  (`archive.named`), with no scan of `hub_versions` under the lock and no new index, and
  `publish`'s reader check is that row's by its key; the retention route's purge of the store's
  files fails apart from the PHI purge (`store_files: "failed"`, the run `partial`).
  (7) The lock's baselines, rewritten from a whole run on Postgres: `_insert`'s bytes are its
  version's row and event alone (9,835, not 323,323) and `publish`'s its version's row and
  event (10,200, not 41,022); `purge_archives` is a new site of one statement. The converted
  sites' statements fall to one, and their rows rise (to 6 to 9): their opening's rows now
  count under the lock (its stamps row and the chain's head) with the rows its reads lock,
  which before were read as statements of their own or not at all (`add_part` its upload and
  the size of its other parts, for the size predicate; `begin_upload` the uploads left a day,
  their parts' keys and the count of the organization's uploads under way; `finish_upload` its
  upload and its parts' keys; a job's row for `advance`, `_keep`, `_release` and `_fail`).

### Batch 3b: the ten leave the lock (release N+1)

- Each of §2.5's ten sites takes `unchained()` in place of its exclusive session; nothing else
  changes. Ships in the release after batch 3's (§2.5, "Rollout"), with the upgrade note.
- **Acceptance:** the side-by-side case of §2.5 (N and N+1 on one database, `add_part` on one
  upload and `_keep` against `_release` on one job, on Postgres, N's sessions refusing a row
  N+1 holds at once and another organization's chained writes finishing as with nothing held);
  the same two-thread cases as
  batch 3, now without the chain's lock; the ten gone from the ratchet; on SQLite each runs in
  one `BEGIN IMMEDIATE` (a crash between `add_part`'s delete and insert, planted, leaves the
  part as it was).
- **As built (2026-12-08):** (1) An unchained session's locked reads are `FOR UPDATE`, waited
  for the lock's bound (`Read.statement(nowait=...)`, chosen in `_opening_statements` by whether
  the chain's head is read); a row still held then is `StoreBusy("row")`. (2) `begin_upload`'s
  count (as-built point 4 of batch 3) is held by an advisory lock of two keys on the
  organization's name (`Backend.unchained(alone=...)`, `_alone_keys`), not by its usage row:
  `store_usage` has no row before the day's first write, and locking it from outside the lock
  would make `_insert`'s and `create`'s chained upserts of it wait behind an unchained
  transaction (W). Beside release N, whose `begin_upload` takes it not, the bound of uploads
  under way could be passed by one: closed by batch 3c, which keeps `begin_upload` under the
  chain's lock in this release. (3) `add_part` is one upsert since batch 3, not a delete and an insert: the
  planted crash is between its write and its `COMMIT` (`db.commit.before`), on SQLite
  (`tests/test_unchained_sites.py`). (4) The side-by-side case runs the released 0.4.0 (added
  to the older releases) beside this tree, its sites stepped by `older_driver.py`
  (`add_part`, `job_keep`, `job_release`), N+1's sessions held at `db.commit.before`
  (`tests/test_older_releases.py`); on 0.4.0's tree it fails (N's `add_part` waits for the
  chain's lock 5 s, another organization's decision 55 s). (5) `store_jobs` becomes a table
  written both ways, W's (b) (`_finish` and `create` under the lock); `_keep`'s usage is
  written outside it with its `COMMIT` ((d)); the rotation's target moves to the names written
  outside the lock. `add_part`'s and `_keep`'s exemptions (`PART_KEY_BYTES`, `JOB_BYTES`) are
  gone with them. (6) The review's findings, fixed: `record_checkpoint` takes the shape
  this plan gives it (section 2.5), not its opening's read of the day's row (which locks nothing
  where the day has none): `INSERT ... ON CONFLICT (day) DO NOTHING`, then the row read
  `FOR UPDATE`, then replaced where another key signed it; two signers of a new day at once (a
  key rotated while the cron and `mendari checkpoint` run) both sign, the second's kept, and
  neither says the chain was broken (`tests/test_unchained_sites.py`, failing on the opening's
  read). `OrgPins.write` is a compare-and-set: alone with the organization's pins (`alone`), it
  refuses (`StoreBusy("row")`, the pull sent again) a pin another writer changed since its
  caller read them, never overwriting another pull's accepted key, nor merging a first-use pin
  that a serial order would have refused. An unchained session's locks share what its work has
  left (`within`, a stop's drain) equally (`_wait_left`; `unchained(after=...)` for the waits
  after its opening): `_keep` counts its `usage_ledger` upsert's (with batch 3c, the only
  user of `after`; `begin_upload` and `record_checkpoint` run under the chain's lock in 0.4.1,
  where nothing waits, and take this accounting in N+2). `tests/test_no_wait_under_lock.py` has `_keep`'s case of
  section 2.7, item 3 (a process stopped in its last trip; A's report upserting that
  organization's `usage_ledger` row under the chain's lock finishes as with nothing held; seen
  failing with `_keep`'s usage sent in a trip of its own), and the side-by-side case the other
  order at once (N's `_keep` holding the job's row, N+1's `_release` waiting for it). On SQLite
  the two-thread cases, the planted crash and the side-by-side race loop guard the invariant,
  not the switch (one writer), as their docstrings say. (7) `lock_bytes.json`: the batch's
  rewrite moved `publish_evaluation` from 4,521 to 4,522 bytes, a digit of a test's data (not
  one of the ten, inside `BYTES_ROOM`); main's 4,521 is kept.

### Batch 3c: two of the ten keep the lock in N+1, and leave it in N+2

- **Why (the owner's decision, 2026-12-08):** two of batch 3b's sites are not safe beside
  release N (0.4.0) out of the chain's lock, and the gap is closed rather than documented.
  `AgentStore.begin_upload` counts an organization's uploads under way over rows no row lock
  holds: N+1 alone with the organization's name and N under the chain's lock exclude nothing
  from each other, and one begun by each at once passes the bound by one.
  `_Verification.record_checkpoint`, insert-then-lock, holds an uncommitted day's row across
  round trips outside the lock, and N's `record_checkpoint` waits for it holding the chain's
  lock (an older release kept waiting with the chain's lock held, which the upgrade notes say
  never happens).
- **Release N+1 (0.4.1), the plan's own two-release pattern:** each of the two runs in an
  exclusive session (the chain's lock, as in N) and is alone with its name inside it
  (`Backend.session(alone=...)`, a converted session's opening tries
  `pg_try_advisory_xact_lock` of the name's two keys after the chain's head: held elsewhere,
  `StoreBusy("row")` at once, tried again by `retried`, never waited for under the chain's
  lock). `begin_upload`: `store_uploads:<org>`; its stale uploads locked `SKIP LOCKED` in
  its opening (one a client still sends parts to is passed over, never a refusal of every
  organization's upload: the batch 3b round's review, nit 4) and their parts locked `NOWAIT`
  after it, keyed on exactly the ids it locked.
  `record_checkpoint`: `checkpoint_statements:<day>`; its shape stays insert, read `FOR UPDATE
  NOWAIT`, update. Nothing they wait for under the lock: N and N+1 both serialise them on the
  chain's lock, and the names are held outside it only by N+2.
- **Release N+2 (the release after 0.4.1): both leave the lock,** each in an unchained
  transaction alone with the same name (`unchained(alone=...)`, waited for; `record_checkpoint`
  takes the day's name before its insert, so that N+1's try sees it), the locked reads waited
  for (`FOR UPDATE`) and counted (`after`). N+2 runs beside N+1 only, which takes the chain's
  lock and tries the names: no 0.4.0 may serve beside N+2 (its upgrade note says so).
- **Held by:** the ratchet (both sites back in `tests/baselines/lock_*.json` with their N+1
  shapes, from a whole run on Postgres); `tests/test_unchained_sites.py`
  (`test_none_of_the_eight_takes_the_chains_lock`,
  `test_begin_upload_and_record_checkpoint_keep_the_chains_lock`,
  `test_a_name_held_outside_the_chains_lock_never_stalls_it`, seen failing with the name's lock
  waited for: `StoreBusy("lock")` after the lock's bound); W's inventory lists `store_uploads`
  and `store_upload_parts` under (b) (`tests/test_no_wait_under_lock.py`,
  `test_a_stale_uploads_held_rows_never_hold_a_new_upload_up_nor_b_writes`); the side-by-side
  case begins uploads for one organization from 0.4.0 and this tree at once, held each way and
  raced, never past the bound (seen failing with `begin_upload` unchained: 4 under way of 3).
- **As built, N+2 (2026-12-09, `eng/e3-batch-3c`, the release after 0.4.1):** (1)
  `begin_upload` is `unchained(reads, alone="store_uploads:<org>", after=1)`: the stale uploads
  still `SKIP LOCKED` in its opening, their parts locked `FOR UPDATE` after it, keyed on exactly
  the ids it locked (`after`: that one wait). `record_checkpoint` is
  `unchained(alone="checkpoint_statements:<day>", after=2)`: the day's name taken in `BEGIN`'s
  pipeline, before its insert; the shape kept (`INSERT ... ON CONFLICT (day) DO NOTHING`, the row
  read `FOR UPDATE`, replaced where another key signed it; `after`: the insert's and the read's
  waits). (2) Nothing calls `retried_alone` or an exclusive session's `alone` any more: both
  are removed (`retried_alone`, `_NotTheName`, `_alone_checked`, `Backend.session(alone=...)`,
  the `alone` role of `_opening_statements` and its `pg_try_advisory_xact_lock`); `_alone_keys`
  and `unchained(alone=...)` stay (`OrgPins.write` and the two). (3) Beside 0.4.1, checked: N+2
  holding a name, 0.4.1's opening (the chain's lock, then the try) is refused `StoreBusy("row")`
  and tried again by its `retried_alone` (half the lock's bound), never waiting under the
  chain's lock (its other reads there are `SKIP LOCKED` or plain); 0.4.1 holding both, N+2 waits
  for the name outside the chain's lock behind a session that itself waits for nothing; both
  count, and insert the day's row, only while holding the same name, so the bound holds and the
  day's second signer replaces the first's statement (neither is `statement_refused`). 0.4.0
  takes no name: it may not serve beside N+2 (CHANGELOG, Upgrades). (4) Held by: the ratchet
  (both sites gone from `lock_*.json`, from a whole run on Postgres); `tests/test_unchained_sites.py`
  (`test_none_of_the_ten_takes_the_chains_lock`; the two-upload and two-signer cases synchronised
  on the name's waiters, not the chain's; `test_a_name_held_elsewhere_is_waited_for_outside_the_chains_lock`;
  both in `test_an_unchained_sessions_waits_together_end_by_its_instant`), each seen failing on
  0.4.1's source; `store_uploads` and `store_upload_parts` leave `BOTH_WAYS` (written outside the
  lock only, `test_an_uploads_start_and_the_days_statement_are_written_outside_the_lock_only`),
  and `tests/test_no_wait_under_lock.py`'s stale-upload case becomes
  `test_a_stale_uploads_held_rows_are_passed_over_or_waited_for_outside_the_lock`; 0.4.1 joins
  the older releases with a side-by-side case (`test_release_n_plus_1_and_n_plus_2_share_the_names_of_the_two_sites`:
  uploads held each way and raced, the day's checkpoint held each way and raced; seen failing
  on 0.4.1's source), and the 0.4.0 case begins its uploads from 0.4.0 and no longer runs this
  tree's `begin_upload` beside it. (5) Review round (two reviews): an unchained session's
  `waits` count no read that passes over held rows (`Read.skip`: `begin_upload`'s stale
  uploads), so its name's wait and its parts' wait each get half of what is left, not a third;
  the tests' `pg_locks` counts (waiters of the chain's lock, of a name, of a table's rows) are
  of the test's own database only, as the chain's key and a day's name are the same in every
  xdist worker's database on the shared server (seen: a whole run failed once on another
  worker's waiter for the chain's lock).

### Batch 2b: the decision's record in one statement (designed, reviewed, parked behind a trigger)

Added by ADR-0038's D1 from trials T6, T8 and T9, after this plan's review. Its design was then
reviewed on its own, in two lenses (chain integrity; cost and yield), each finding verified
adversarially: approved with corrections, twelve findings kept, each resolved below and in
"Review" (I-1 to I-7, CY-1 to CY-5). T6 was run again as the engine would run it, with no
server-side prepared statements (`prepare_threshold=None`, `core/db.py`'s pools), and with the
statement's real parts in the model (ADR-0038, "T6 again, as the engine runs it"). On those
figures **batch 2b is parked**: it is built only once the trigger below fires, from the design
written here, which stands corrected. The owner may still choose to build it ahead of demand;
that choice is recorded if made.

**What it would build.** The record on Postgres in T6's form, id first: `BEGIN` and
`pg_current_xact_id()` before the lock, then, in one pipeline, `arrived`, the lock with
`granted`, one statement that reads the head and the record's facts, stamps the time, hashes
the events in SQL and inserts every row, and `COMMIT`. SQLite keeps stage 1's form, which stays
in the code as SQLite's path and as the answer to any fact the statement leaves undecided (5).

1. **One fixed text.** The statement's text never varies with the record: the events, notes,
   sealed inputs and usage rows are passed as arrays (`unnest(...) WITH ORDINALITY`), not as a
   values list whose length varies, so one text serves every record from 1 event to
   `_APPEND_BATCH` (500), and could be prepared once where a route keeps prepared statements
   (8).
2. **One head-time grammar, in both forms** (I-1). A head time is read only if it matches
   `^[0-9]{4}-[0-9]{2}-[0-9]{2}T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](\.[0-9]{1,6})?(Z|[+-](0[0-9]|1[0-5]):[0-5][0-9])$`.
   The same expression goes in front of `clock._instant`, so stage 1 refuses exactly what the
   statement refuses: a deliberate narrowing of stage 1, for heads only an altered database
   holds (`+0000`, `+00`, `,5`, seven fractional digits or more, a space for `T`, `23:59:60`,
   `24:00:00`, an offset past `15:59`, which Postgres refuses with `22009`). Every form a
   release writes matches it: `utc_iso()` and the registry's `isoformat(timespec="seconds")`
   (both `+00:00`, read in 0.1.2 as in this tree), Postgres's `to_char(... "+00:00")` and
   SQLite's `strftime('%Y-%m-%dT%H:%M:%f+00:00')`; the older-releases job holds it by chaining
   after each released writer's head. In the statement the cast sits under a `CASE` branch,
   never behind an `AND`, so it runs only on a head that matched. A head that matches and still
   does not parse (a 30th of February: `22008`; `22007` or `22009` should either appear) is the
   one error a cast can raise: the client maps all three to one try in stage 1's form (5),
   which raises `ChainHeadUnreadable` naming the row's seq, as Python's `fromisoformat` refuses
   the same dates.
3. **Typed ids in the refusal text** (I-2). A refusal raised before `COMMIT` carries what the
   client needs to answer as stage 1 does, and only ids the store made itself, each held to its
   form in SQL before it is put in the text: the first hold in force (`[0-9a-f]{16}`,
   `ids.token_hex(8)`, the form of every release since 0.1.2), unvouched as `0` or `1`, the risk
   approval in force or none (`[0-9a-f]{16}` or `-`), the head's seq (an integer), the
   protection mode (`hash` or `encrypt`). An id outside its form is carried as `?` and answered
   by stage 1's form (5). The client parses the text into `StopsMoved` (whose rebuild names the
   hold in its hold text and reads the override by the approval id), `ChainHeadUnreadable` and
   the protection error (`_refuse_marked`, which remembers the mode in `self.protected`), so the
   rebuilt record names what stage 1 would have named for the same state under the lock, with
   no round trip added. ADR-0038 point 2's rule becomes "never a value a request supplied".
4. **The epoch is chain content, not a refusal** (I-3). The marking event (`input_hash.epoch`
   under `KEYS_CHAIN`) is in the hashed list only `WHERE NOT EXISTS` the epoch's settings mark,
   and the list is numbered (`row_number()`) after that condition, before it is hashed, so
   `prev_hash` links hold either way; the settings insert takes the same condition. The counts
   admit the pair together, settings 0 with `n` events or settings 1 with `n + 1`, and nothing
   else; the statement returns whether it marked, so the client's `Written` lists what was
   written as stage 1's does. Another process marking the epoch between the read before the
   lock and the statement is simply the first case.
5. **What the statement cannot decide as stage 1 does goes to stage 1** (`undecided`). An
   expiry outside its grammar (6), an id outside its form (3), or a cast's `22007`, `22008` or
   `22009`: the statement writes nothing and the client tries the record once in stage 1's
   form, which reads and decides in Python exactly as today. It costs a round trip only where a
   row holds what no release writes; it makes the two forms equal by construction where they
   could otherwise differ.
6. **The approval's expiry is read as `_decisions._instant` reads it** (I-4). The approval in
   force is taken as stage 1 takes it, the top by text (`ORDER BY expires_at DESC, id LIMIT 1`),
   then compared with the stamp: `CASE WHEN expires_at ~ '(Z|[+-][0-9]{2}:[0-9]{2})$' THEN
   expires_at::timestamptz ELSE expires_at::timestamp AT TIME ZONE 'UTC' END > at::timestamptz`,
   so an expiry with no offset is UTC whatever the session's `TimeZone`. The expiry grammar is
   the head's with the offset optional; one outside it is `undecided` (5), never `head_time`.
   The statement has two casts, the head's and the expiry's, not "the one cast".
7. **One `CASE` raises the refusals, in stage 1's order** (I-5): `undecided`, then the
   protection (`phi`), the retired key (`retired`), the head (`head_time`), the stops (`stop`),
   each as `('mendari.refused:<fact>:<ids>')::int`, `22P02` before `COMMIT`. `epoch` is not
   among them (4).
8. **Prepared or not, decided when it is built.** The engine prepares nothing
   (`prepare_threshold=None` on every pool, for transaction-mode poolers). Unprepared, the
   statement is parsed and planned after the lock is granted, every record: the model held the
   lock 1.0 to 1.3 ms at the server, against 0.25 to 0.40 ms prepared (a lone caller, ADR-0038,
   "T6 again").
   The build measures both on the deployment's route and prepares the one statement explicitly
   only where that route keeps prepared statements (direct; PgBouncer 1.21 or later with
   `max_prepared_statements`; the hosted pooler, checked there), with a fallback to unprepared
   where it does not.
9. **The lock's hold and wait, measured at the server** (CY-4). With no opening, the pipeline's
   lock statement returns `granted` (`clock_timestamp()`), a statement before it `arrived`, and
   the record statement its `ended`; hold is `ended - granted`, wait `granted - arrived`, both
   at the server, the commit's cost excluded as on stage 1. They fill the session's `opened`
   (`arrived`, `granted`) and `ended`, so `PostgresBackend._lock_timed` reports them under the
   same kind, a cut answer's hold unknown as today; the access line's `lock_held_ms`, group
   commit's trigger and the bench's lock share read the same figures. `tests/test_lock_times.py`
   gains a 2b case.
10. **Usage in the same statement** (D3): the `usage_ledger` upsert, conditioned as every row.
    Its day is the engine's clock (`clock.today()`), read just before the pipeline is sent
    rather than under the lock; with the clock pinned the two forms write the same day.
11. **Mark-neutral.** No DDL, table, event kind or payload key: rolling back is a release with
    no migration.
12. **Hashed fields are ASCII, checked at run time** (re-check, nit 5). SQL hashes
    `convert_to(..., 'UTF8')`, which equals Python's UTF-8 bytes whatever the server's encoding
    only for ASCII text. So 2b's path checks, in the client before the pipeline is sent (before
    `BEGIN`, so outside the lock), that every hashed field (each event's subject, kind and body,
    and the clock's stamp where the override gives one) is ASCII (`str.isascii()`); canonical
    JSON escapes everything past ASCII, so no release's record fails it, and a record that does
    is written in stage 1's form, which hashes in Python. The check is code in the path, not an
    assertion a test makes; the property test confirms it (a case with a non-ASCII field goes to
    stage 1's form and its rows equal stage 1's).

**Acceptance, if built.**

- **The property test** (I-6), against stage 1's code kept in the tests, varies what 2b
  changes. Each case builds `Prepared` from real `DecisionResult`s (PHI off, hash and encrypt;
  with and without a requester; outputs and actions from 0 to many, up to `_APPEND_BATCH`
  events; notes, sealed inputs, usage) and writes the **same `Prepared` object** through both
  forms into two databases set to the same state, so no id, salt or sealing nonce differs. The
  database's time is pinned by a `$now` parameter, separate from the override flag
  (`chain_uses_clock`), which passes through the same comparison SQL, so the production branch
  (the database's time against the head) is compared, not only the override's. States varied:
  the head's time before, equal to and after now; heads of every case in 2 (on both forms); the
  epoch marked, unmarked, and marked between the read before the lock and the statement; holds,
  registry approvals and risk approvals with expiries with and without an offset, mixed, and
  expiring exactly at the stamp, under a session `TimeZone` that is not UTC; two refusal facts
  at once; seq order under concurrent writers. It compares every row of `settings`,
  `decisions`, `notes`, `decision_inputs`, `usage_ledger` and `audit_events`, seq order
  included, straight and pooled, and runs `check_stop_order` and `verify` over the result.
  It confirms point 12's run-time check: every hashed field it generates is ASCII as canonical
  JSON writes it, and a case with a non-ASCII field is written in stage 1's form, rows equal. Randomness is
  controlled: a seeded generator, its seed printed with a failure.
- **The bench** (CY-2, CY-3, I-7), `scripts/bench_chain.py` with the metered scenario, as a
  paired, interleaved A/B: stage 1's build and 2b's alternating, at least 5 pairs a shape, on
  one server, each run's load and round-trip time recorded; a pair is void if its two arms'
  round-trip times differ by more than `SLOWER_PATH`. After every shape of every run it runs
  `AuditStore.verify` and `check_stop_order`, and any finding fails the gate. With `s` the
  larger of the two arms' spreads ((max − min) / median of a figure's runs) and `m` =
  max(0.10, `s`):
  - **Where the lock binds** (a shape added for this gate: 4 processes x 16 callers at 1 and
    5 ms, straight and through PgBouncer), valid only where stage 1's lock share in the same run
    is 0.85 or more: 2b ships only if the median of its pairs' ratios is at least 1 + `m`.
  - **Every existing shape at 1 and 5 ms** (8 callers, 1 and 2 processes, and a lone caller at
    5 ms, both routes): the median pair ratio at least 1 − that figure's own tolerance
    (`figure_tolerance`; a lone caller at 5 ms 0.12 straight and 0.10 pooled), p95 held to the
    same; 2b is expected to gain nothing there (stage 1's lock share 0.07 to 0.61, its wait at
    8 callers no greater than a lone caller's). A lone caller at 0 and 1 ms, which the baseline
    holds to no tolerance, is reported beside the gate.
  - **The install's shapes** (0 ms, 1 process at 8 and 28 callers and 2 processes at 8, both
    routes), defined as non-inferiority. At 0 ms the lock is busier than at 1 or 5 ms: stage 1's
    lock share 0.56 to 0.59 on 1 process and 0.737 and 0.725 on 2, the wait at 8 callers over
    2 processes 1.58 to 1.69 ms at the median against a lone caller's 0.45 to 0.49
    (`tests/baselines/bench_chain.json`). The rule: the median pair ratio at least 1 − `m`, and
    the decisions' p95 at most (1 + `m`) times stage 1's. Expected: the rate level on 1 process
    (bound by the process), at most a little above it on 2, where the lock is nearer binding;
    the hold at the server shorter than stage 1's as built (2.5 to 2.8 ms at the median on 1
    process and 2.1 to 2.2 on 2, stretched by the processes' other threads) though longer than
    T6's stage-1 model (1.0 against 0.4 ms); a rate that falls past `m`, or a p95 that rises
    past it, is a regression.
  - The spreads measured for this design (ADR-0038, "T6 again"): as served, three interleaved pairs a shape: at 1 ms 0.02 and 0.11 straight, 0.21 and 0.19 pooled (stage 1, full); at 5 ms 0.02 to 0.07; so `m` would have been 0.11 to 0.21, and at least five pairs are asked because three spread so.

**The yield, by shape, and the trigger** (CY-5). At the install and at 1 or 2 processes: about
nothing, since stage 1's lock does not bind there. Where several processes or instances write
to one database 1 to 5 ms away and the lock binds: a higher ceiling, about 1000 / (h + c) a
second with h the statement's hold at the server (1.0 ms unprepared, 0.25 to 0.40 prepared, in
the model) and c a commit's cost, against stage 1's about 1000 / (RTT + 0.4 + c): in the model,
with h 1.0 ms unprepared, 1.27 to 1.50 times stage 1's decisions a second at 1 ms (pairs:
medians 1.46 and 1.49) and 3.25 to 4.09 at 5 ms, where the model's writers bind first; with c of
2 ms the ceilings' ratio falls to about 1.1 at 1 ms ((1 + 0.4 + 2) / (1 + 2) = 1.13) and 2.5 at
5 ms ((5 + 0.4 + 2) / 3 = 2.47).
That shape is not measured on the hosted service. So batch 2b waits for **ADR-0033 point 5's
trigger, its condition 2**, read the same way (the access line's `lock_held_ms` at the server,
summed each second across every instance writing to one database, with c added a commit, over
half of the second, or the lock's wait over its hold at the median), together with c measured
where commits are paid (point 5's condition 4). When it fires, batch 2b and group commit are
weighed against each other on those figures: both raise the same ceiling, 2b by shortening the
hold, group commit by sharing c.

### Batches 4 to 6: the sites, by module

Each site converted to §2.1: its reads into its opening, its writes into one `Write` list, its
events staged, its branches unchanged; a property test per site holding its rows and events
equal to today's path (kept in the tests as the reference) for every branch its tests already
reach, and `verify` passing.

- **Batch 4, the engine's audit store:** also W's (d) for `idempotency_keys` (E4 phase 2's
  writes outside the lock, `reserve`, `take_over`, `release`, `partial`, `forget` and `purge`,
  each sent with its COMMIT in one round trip; batch 3 was built before the keys existed);
  `_accounts` (13), `_governance` (7), `_machines` (6),
  `_feedback` (2), `_review` (3), `_retention` (6), `_sessions`, `_operations` (2, with
  `capability_since` kept exclusive, and a two-process test that switches one environment's
  version at once from both and finds `since` never going back), `_reports`, `_decisions`' reads
  (`chain_input_reads`, `reveal_inputs`), `_rotation` (6, with §2.3, the new values only, and the
  byte bound, a row over it rotated alone). `_governance` and `_review` after ADR-0037's phase 1
  (§2.9).
- **Batch 5, the agent store, connections, written rounds, evaluation jobs:** `agent_store` (13,
  `purge` reading its candidates outside the lock and confirming them in its opening, 1,000 keys
  a session, with a test of 70,000 orphans purged whole; `_insert`'s and `add_dataset`'s scans
  before the lock, §2.6), `connections` (2), `written` (5: `assign`'s per-user reads as one join
  and its same-table writes as T3 decides; `create_round` with its usage and its bytes bound),
  `store_jobs` (the chained ones; `_finish` and `create` lock their job's row `NOWAIT`).
- **Batch 6, the registry and the Hub:** `registry` (14), `sites` (7), `site_reports`,
  `evaluations`, with §2.4's parity test first.
- **Acceptance, each:** every converted site at 1 in the ratchet (or listed in
  `LOCK_EXEMPTIONS` within its bound); the bytes baseline lowered; the simulator's committed seeds
  run again and any whose run moved found again, as ADR-0033's build did (each converted session
  hands over at two places where it handed over at many).

- **Batch 4 as built (2026-12-08):** every write site of the engine's audit store is one
  statement under the lock (its opening, then one write sent with its `COMMIT`), and
  `idempotency_keys`' writes outside the lock are sent with their `COMMIT` (W's (d)).
  (1) The lock's baselines, rewritten from a whole run on Postgres: every converted site of
  `core/audit` is at 1 statement (`_accounts` 13, `_governance` 7, `_machines` 6, `_feedback`
  2, `_review` 3, `_retention` 6, `_sessions`, `_operations` 2, `_reports`, `_decisions`' two
  reads, `_rotation` 6), old figures dropped (`_apply_inputs` 67, `first_administrator` 17,
  `accept_invitation` 14 among them); `create_organization` opens no session of its own any
  more, its site is `_Accounts._organization`. A converted site's bytes and rows count its
  opening's reads and the rows they lock, so some rose (`purge_notes`, `end_sessions`,
  `erase_input`), as batch 3's did. The counter (`tests/support/round_trips.py`) now writes a
  converted session's laid-out events (`Session._flushed`, at the end of its block) while the
  session's statements are counted: before, a site that only chains (`chain_input_reads`,
  `reveal_inputs`, `record_card_feedback`, `acknowledge_notice`) had its write counted as its
  closing, with no shape and 0 bytes. (2) Round trips: a review 10 to 3, an action 13 to 7, a
  hold 6 to 3 and a keyed hold 11 to 7 (open, no PHI), each with one statement under the lock.
  (3) A rotation's part is sized as its write sends it (a row's key and its new values, not the
  old values it was read with), so a part fills `LOCK_WRITE_BYTES`; a value past it is a part
  of its own, within `_reseal_bytes` (§2.8, `tests/test_lock_exemption_bounds.py`, on SQLite so
  that the largest value is no figure of the ratchet). (4) A rotation part, a client's
  revocation or key replacement, and `end_sessions` lock their rows `NOWAIT` in their opening:
  a row another transaction holds ends them at once with `StoreBusy("row")`, never retried by
  the store; a route answers `503` with a `Retry-After`, and `mendari phi rotate`, `mendari
  access revoke` and `end-sessions` are run again (docs/deploying-with-phi.md,
  docs/operations/revoking-access.md). (5) The simulator's committed seeds were run again on
  both databases: every seed but one still makes its run. The `forgetting` hold fault's seed
  98 (`two workers an instance`) no longer made its race, its sessions handing over at fewer
  places; it is 34, found again on SQLite and confirmed on Postgres (the first of 23 seeds
  under 300 that make it). Two planted faults patched what a converted session no longer
  calls, and were planted again where the converted code runs: PF-2 marks the decision the
  review's opening read (`_review._row`), and PF-6 swallows a failed commit inside a write sent
  with its `COMMIT` (SQLite's `_commit`; Postgres's `commit_with` for a write that returns no
  rows), each caught on its committed seed on both databases. (6) A key's row taken over past
  its day with fewer or more parts is held by `tests/test_idempotency.py` (3 parts to 2, 2 to
  3, compared before any purge). No mark changes.

- **Batch 5 as built (2026-12-08):** every exclusive session of `agent_store`, `connections`,
  `written` and `store_jobs`' chained sites is one statement under the lock (its opening, then
  one write sent with its `COMMIT`). (0) First, a scenario over every site, on a fixed clock and
  seeded ids, its rows and events dumped and held to what the unchanged path wrote
  (`tests/test_store_rows.py`, `tests/fixtures/store_rows/`, both databases): the converted
  path matches it byte for byte. (1) The lock's baselines, rewritten from a whole run on
  Postgres: `_insert` 7, `add_dataset` 9, `add_key` 5, `revoke_key` 4, `withdraw` 4, `promote`
  10, `retire` 5, `decide_proposal` 3, `purge` 16, `ConnectionStore.set` 7 and `clear` 4,
  `create_round` 5, `close` 8, `next_item` 4, `record_grades` 6, `JobStore.create` 5 and
  `_finish` 5, each to 1; `assign`'s 21 is `_assign_part`'s 1 (its session moved into the
  part). `add_dataset` and `create_round` are listed in `LOCK_EXEMPTIONS` at 1 statement. Bytes
  fell at every converted site but `close` (its opening reads the grades) and `purge`, whose
  figure is now the 70,000-orphan test's part (1,000 keys, 64 KB). The update also raised three
  sites batch 5 did not convert, each earned by the scenario test reaching more of them:
  `begin_upload` (bytes 169 to 216, parameters 6 to 9, rows 7 to 9, and the shape
  `WRITE store_upload_parts,store_uploads`: its second upload drops the stale one with its
  parts), `OrgPins.write` (parameters 6 to 12, rows 7 to 8: pins of two keys) and
  `_Reports.save_report` (bytes 73,479 to 73,480: one byte more in the largest report a run
  saves, not a change of code). `add_dataset`'s byte quota moved to a reader before the lock,
  as `_insert`'s: datasets in flight at once can pass `MENDARI_STORE_ORG_BYTES` by about one
  request body each, as kept (docs/operations/agent-store.md, the threat model's D16 and D17; a
  test: a second dataset kept between the first's check and its commit, the next refused).
  `purge` in parts can take a version's files between several of its sessions, each file once:
  `_insert` tries again while each try loses only files no earlier one did (a test: two parts
  each take one file between sessions, failing with the old single retry). (2) `purge` reads its
  candidates on a reader in one snapshot with the chain's last `seq`, and removes them
  `PURGE_BATCH` (1,000) a session, each opening reading which are still kept and the files of
  every version whose `store_version.created` is past that `seq`; tests: 70,000 orphans purged
  whole in 70 parts, and a version made between the read and the part keeps its files (failing
  with that read taken out). (3) `create_round` refuses a context past `MAX_CONTEXT_BYTES`
  (64 KiB) and a round past `MAX_ROUND_BYTES` (16 MiB of kept texts, contexts, ledger and
  header) before the lock; `ROUND_BYTES` falls from 260 MB to 17 MiB, held by a measured round
  (142 bytes an item beside what it keeps: 17.06 MB at 2,000 items). (4) `assign` writes
  `ASSIGN_PART` (500) assignments a session, so a round's 4,000 stay within one write's
  parameters and bytes; parts give the same assignments as one session (a test with parts of 2).
  It is no longer all or nothing: a part refused (`StoreBusy`, a membership changed, the round
  closing) leaves the parts before it committed, and a second run assigns the rest (CHANGELOG,
  docs/guides/written-output.md; a test: refused at its third part of 2, busy or a membership
  removed, then run again to the round one run gives).
  Its withdrawn assignments are found by one join with the memberships, ended by key beside the
  new rows' insert (T3). (5) `JobStore.create` and `_finish` lock the job's row `NOWAIT`;
  `_finish` answers the row its write made, and `_insert_report` returns its writes with its
  event staged (`_add_usage`, used by nothing else, is gone); a held row refuses the report at
  once (`tests/test_no_wait_under_lock.py`). (6) Round trips: no baseline names these sites, and
  `MENDARI_ROUND_TRIPS=update` wrote no change. (7) The simulator's committed seeds were run
  again on both databases in the whole runs: every seed still makes its run (no seed moved).
  No mark changes.
- **Batch 6 as built (2026-12-09):** every exclusive session of the registry (`hub/registry.py`),
  its sites (`hub/sites.py`), their reports (`hub/site_reports.py`) and publisher evaluations
  (`hub/evaluations.py`) is one statement under the registry's lock: its opening, named reads
  (`hub/opening.py`: `Opening`, `found_in`; on a reader the same reads run one by one, so a check
  made before the lock reads what its session reads again), checks in Python, then one write sent
  with its `COMMIT`. (0) First, from the unchanged code, a scenario over every site through its
  branches (namespaces made, refused and retyped; tokens past their caps; keys added, refused and
  revoked; versions published, counter-signed or not, one refused under the lock with its archive
  dropped and one whose archive a purge took first; claims made, refused, approved and decided
  twice; reviews, recalls, a deletion; sites registered, verified, refused and closed, their keys
  added and revoked; tickets issued, replayed, corrected and withdrawn, with the nonces'
  housekeeping; reports accepted; evaluations published, sent again and superseded), on a fixed
  clock with every draw seeded, its tables dumped and held to what that code wrote
  (`tests/test_registry_rows.py`, `tests/fixtures/registry_rows/`, both databases, its own
  commit): the converted path matches it byte for byte, rows, events, chain hashes and
  signatures. (1) The lock's baselines, rewritten from a whole run on Postgres:
  `decide_claim` 17, `accept_submission` 16, `request_ticket` 16, `publish` 13, `countersign`
  13, `publish_evaluation` 13, `withdraw_ticket` 10, `claim` 9, `add_site_key` 8, `add_key` 7,
  `delete` 7, `recall` 6, `revoke_key` 6, `revoke_site_key` 6, `create_namespace` 5,
  `mint_token` 5, `review` 5, `revoke_token` 5, `close_site` 5, `decide_site` 5,
  `register_site` 5, `set_publisher_type` 4, each to 1 (`purge_archives` was 1 already); none is
  listed in `LOCK_EXEMPTIONS`. `request_ticket` keeps its two sessions (the nonce spent whatever
  follows, then the ticket), each at 1. Each site's largest statement now carries its opening's
  reads with its writes, so its parameters rose (7 to 36 at most, `decide_claim`) and its rows
  (2 to 13 at most); its bytes fell at every site but `publish` (10,200 to 10,995: its one
  statement carries the opening's five reads beside the version's row, the largest of the old
  thirteen alone) and `close_site` (475 to 478). `JobStore._finish` keeps main's 50,436 bytes
  and `_Reports.save_report` its 73,480 (runs saved reports 17 and 2 bytes smaller with no change
  of code: noise inside `BYTES_ROOM`, kept as batch 3b kept its figure). (2) The chain hashes each row
  as its write lays it out (`record_event(stored=(kind, row))`, checked against the table's
  columns as the schema makes them, `COLUMNS`), never read back after the write; an update's
  row is the opening's `SELECT *` with the change applied. Section 2.4's property test
  (`tests/test_registry_row_projection.py`): for each of the 16 kinds on SQLite and on Postgres,
  every projection the scenario's sessions lay out equals `SELECT *` of its row after the
  commit (`_row_sha`), read on a connection of its own, and the columns the database gives back
  are `COLUMNS`, in order; the text a request gives, drawn for every kind whose row holds one
  (`DRAWN`: namespaces, publisher tokens, claims, reviews, recalls (their record's reason),
  deletions, key revocations, sites and site keys), of every class of character but a surrogate
  and NUL where the text is free and every printable class where `_label` takes it (Hypothesis,
  25 draws a database, `derandomize`d so the bytes the ratchet holds are the same at each run,
  and one example that is not ASCII), is stored as laid out, each kind storing a draw that is not
  ASCII; `verify` passes after each. The kinds not drawn hold no text a request gives (ids, keys,
  hashes, times, states) or a record a key signs (`versions.metadata`, `acceptances.record`,
  `evaluations.body`, `site_reports.body`: canonical JSON, as `yanks.record` is). No kind
  needed an exemption; no kind names `hub_archives`. The openings lock no row: every table they
  read is written only under the registry's lock, but `hub_archives` (an insert that does
  nothing on a conflict, before the lock), `hub_site_nonces` (below), `hub_token_use`, the rate
  buckets and the idempotency keys, none of which a converted site updates from what it read.
  (3) A site record's old nonces leave the lock: forgotten after the session that spent one
  (`request_ticket`, `withdraw_ticket`), in an unchained transaction whose opening reads
  `FORGET_BATCH` (1,000) old keys and locks none, and whose one delete, sent with its `COMMIT`
  in one round trip, takes each by its key where it is still old, on Postgres only those it
  locks inside that statement (`FOR UPDATE SKIP LOCKED`, keyed to the range the opening read):
  no row lock of it outlives a statement the server runs alone, so a process stopped anywhere
  holds none (section 2.5). Its count is the guard's, returned. Before, each such session
  deleted every old nonce under the lock; the rows differ only while more than 1,000 are old at
  once, and the next session forgets the next 1,000. It is best effort: a forgetting that fails
  (a busy store, a lost connection) is logged and changes no answer (the review found the first
  build answered a kept withdrawal `StoreBusy` or `PartlyDone`). **Beside 0.4.1**, which deletes
  every old nonce in its site record's session under the chain's lock (no mark rises, so it is
  not fenced): the first build locked the old rows in its opening, between two round trips, and
  0.4.1's delete waited for them under the chain's lock (the review reproduced 3 s to its lock
  timeout; the new side-by-side case saw 5.02 s and `StoreBusy`); now its delete passes over
  them, and 0.4.1's held delete is passed over at once. `hub_site_nonces` is listed in
  `BOTH_WAYS` as (d), with its cases (`test_a_stopped_forgetting_of_nonces_holds_no_key_a_spent_nonce_waits_for`:
  stopped once its delete and `COMMIT` left; `test_a_forgetting_of_nonces_stopped_after_its_opening_holds_no_row_a_delete_waits_for`:
  stopped after its opening, a delete of the same row under the lock within a statement's
  bound, seen failing on the first build), the side-by-side case with 0.4.1
  (`tests/test_older_releases.py`, `test_release_n_plus_1_and_this_tree_forget_a_sites_old_nonces_side_by_side`,
  its driver's `withdraw_ticket` step), and `tests/test_site_tickets.py`'s cases of the bound
  (`FORGET_BATCH` at 2: 7 nonces, 5 old, one at the cutoff kept), of a held row passed over at
  once, and of a failing forgetting answered 201 and 200 (CHANGELOG, Upgrades).
  (4) What stays under the lock
  as CPU (section 2.6), measured on this Mac: a counter-signature is 54 µs (Ed25519, 2,000
  signatures), and the check `countersign` and `decide_claim` make of each version they sign
  (`_not_genuine`: the archive hashed and its signature verified) about 1.0 ms for the demo
  agent's 22,979-byte archive, both once a version listed; the waiting versions' archives come
  in the opening (`_WAITING`, joined with `hub_archives`). (5) Round trips: no baseline names
  these sites, and `MENDARI_ROUND_TRIPS=update`, direct and through PgBouncer, wrote no change.
  (6) The simulator's committed seeds were run again on both databases (the whole runs on
  Postgres, `tests/test_simulator*.py` alone on SQLite): every seed still makes its run (no
  seed moved). No mark changes: no table, event or payload key changed.
  (7) The review round (two independent reviews): `found_in` refuses, in a converted session, an
  opening that is not the one the session read (`Session.reads`; a helper's own `Opening`, as
  `_site_row`'s, would have found the session's first read's rows). `delete` reads the version
  that can need its archive by its key, the version being deleted (an archive names its
  agent and version, checked by the publish that kept it, as `purge_archives` keys it), no
  longer every version on `archive_sha256`, which no index holds. The opening reads that stay unbounded, each the same query the
  session ran under the lock before the batch: `review`'s next ordinal (`MAX(ordinal)` over
  `hub_reviews`: a review is an operator's act, a few a version), `mint_token`'s tokens of the
  organization (bounded by its cap of live tokens, with the revoked ones it keeps),
  `_live_reads`' superseded reports of a site (one a correction), and `countersign`'s waiting
  versions with their archives (those published while the registry had no signing key, signed
  once); each moves before the lock as a hint, or gets its index, when one grows. The ratchet's
  same-table report reads each write a data-modifying `WITH` carries (`round_trips.written`):
  `publish_evaluation`'s insert and update of `hub_evaluations` is listed again, with the four
  earlier sites a `WITH` had hidden (7 sites in all). The lock's baselines were rewritten from a
  whole run on Postgres (`update`), then held (`check`) over another: no statement count, row
  count or shape moved; bytes rose only where the drawn text now reaches a site (`recall` 1,252
  to 1,544, `register_site` 565 to 961, `review` 746 to 969, `delete` 717 to 969 with its keyed
  read, `mint_token` 674 to 965, `revoke_key` 520 to 830, `revoke_site_key` 570 to 824,
  `decide_site` 523 to 801, `add_site_key` 658 to 782, `close_site` 478 to 750, `claim` 1,053 to
  1,212), each a session's parameters, the same statement; the noise of `_Decisions.record`,
  `save_report` and `JobStore._finish` (1 to 17 bytes lower) kept at the earlier figures. Round
  trips: no baseline names a hub site; `delete` adds one reader's read before the lock. The
  whole suite passed on SQLite too (`tests/test_simulator*.py` and its committed seeds among it),
  and on Postgres in both whole runs, direct and pooled round trips included: no seed moved.

### Batch 7: the opens, and the ratchet held to 1

- An open of a current schema reads its mark and catalog in its opening; `[open: schema]` listed.
- The ratchet's check: every site at 1 but `LOCK_EXEMPTIONS`; the standard's row 4 rewritten
  (D1).
- **Acceptance:** the whole suite on Postgres under `MENDARI_LOCK_RATCHET=check` with the
  baseline's every figure 1 but the listed; a cold start of a current schema at 0 statements.

- **Batch 7 as built (2026-12-09):** (0) What `[open]` and `[open: schema]` name: the counter
  (`tests/support/round_trips.py`) keys a store's open `[open: schema]` when a statement of it
  made or changed the schema (DDL), `[open]` otherwise; its statements are those after its
  opening, counted from `check_baseline`. Does a current schema's open need the chain's lock at
  all? Its reads alone would be consistent in one snapshot (a schema and its mark commit
  together), but without the lock an older release started during a newer one's migration
  would open on the old mark and be fenced at its first write, where with it it waits for the
  migration and is refused at its open ("made by a newer Mendari"), as ADR-0028 has it. So the
  lock stays, and the open's reads move into the round trip that takes it. (1) On Postgres the
  open's opening is one pipeline (`_schema_opening`, `core/db.py`): `BEGIN`, the schema's lock
  and its bounds, a read of the catalog (`_SCHEMA_CATALOG`: the mark's table, the chain and
  every table and index the schema makes, each with whether it is a table or an index and has
  columns, as `columns` and `relations` read them) and the read of the mark (`_SCHEMA_MARK`);
  `check_baseline` and `_missing` judge that read (`SchemaRead`) in Python, the same judgement,
  and the open commits. The mark's read cannot fail where its table is not there (an empty
  database, a pre-release one): it finds the table as it runs (`to_regclass`) and reads it only
  then, through `query_to_xml` (core Postgres, no XML library needed), NULL where it is not
  there; a value no XML holds is refused as any mark no Mendari writes
  (`test_a_mark_no_mendari_writes_is_refused_as_the_opening_reads_it`). So no opening is ever
  rolled back and its lock let go before the open judged what it read: the first build did
  (nothing in the package makes a savepoint, `test_no_savepoint_is_made_in_the_package`), sent
  the opening again without the mark's read, and, where another open had made the table
  meanwhile, read the mark under the lock, which review found in 21 of 30 racing cold starts of
  an empty schema.
  `test_cold_starts_racing_on_an_empty_database_run_no_statement_under_the_lock_but_one`
  (3 races of 6 opens, each store): one open makes the schema (3 statements), every other runs
  0 in 2 round trips; it fails on the first build. A migration's missing tables and indexes are
  read before it: a migration only adds columns, which `test_a_migration_only_adds_columns`
  (`tests/test_migrate.py`, every store from every older mark) pins. SQLite's open is
  unchanged. The round trip is ended on the client past the schema lock's wait, the ordinary
  statement's bound and the margin
  (`test_a_cold_start_whose_server_stops_answering_as_it_reads_the_schema_ends_soon`, frozen as
  the catalog's read passes); with either bound off the lock and the reads are two round trips,
  each ended past its own, as before the batch
  (`test_a_cold_start_with_one_bound_off_keeps_the_other_on_the_client`, direct and pooled).
  Both on, a server that stops answering as the reads run after a lock granted at once is cut
  past both bounds (60 s more at the defaults), not past the reads' alone: one round trip cannot
  tell when the lock was granted; the open as a whole is still cut no later than before (the
  two waits and one margin, where it was the two waits and two margins). (2) Figures, rewritten
  from a whole run on Postgres:
  `_Base.__init__ [open]` 3 to 0, `RegistryStore.__init__ [open]` 3 to 0 (bytes 1,373 and 414
  to 0; rows 87 and 31 to 85 and 29, the catalog's rows its opening returns), `[open: schema]`
  8 to 5 and 7 to 4 (a migration from `/1`: its ALTER TABLEs, then the schema's script, the
  fence's and the mark; an empty database's 3). `tests/test_lock_ratchet.py`'s
  `test_a_cold_start_of_a_current_schema_runs_no_statement_under_the_lock`, for each store: a
  current schema, an older one not told to migrate, a newer one and a pre-release one each run 0
  statements under the lock and hold it past their opening for their end alone (2 round trips
  in all, the pre-release one too); an empty database 3, a migration from `/1` 5 and 4. The
  outcomes are the same on SQLite and Postgres (`tests/test_schema_baseline.py`,
  `tests/test_migrate.py`, `tests/test_writer_fence.py`, both databases). (3) Listed in
  `LOCK_EXEMPTIONS`: `_Base.__init__ [open: schema]` at 5 and `RegistryStore.__init__ [open:
  schema]` at 4 statements; `_Decisions.record`'s statements bound 1 (it was None, "its
  baseline's"), and `LockExemption.statements` is an `int`: no site is left unconverted. (4)
  The check is strict: `HELD_TO_ONE` is set, so a site over 1 not listed fails whatever its
  baseline says (`test_a_site_of_lock_exemptions_is_held_to_its_own_bounds`, and the xdist probe,
  whose 4-statement site fails "held to 1" against its own baseline of 4). The
  baseline: 96 sites, every one at 1 but the two `[open]` at 0 and the two `[open: schema]`;
  the noise of `_Decisions.record`, `save_report`, `JobStore._finish` and `publish_evaluation`
  (1 to 17 bytes lower) kept at the earlier figures. (5) The counter's `held_trips` no longer
  subtracts an opening pipeline's statements (`held_shared`). (6) `docs/engineering-standard.md`
  row 4 rewritten (D1): held, one statement under the lock at every site but the listed, the
  lock held for one round trip; still to hold, a write in no round trip held (batch 2b, parked).
  (7) Round trips: no round-trips baseline changed (none names an open);
  `test_a_session_is_counted_in_its_three_parts` counts a new database's open by its opening's
  round trips (one: its statements are sent together, the counter's `shared`), where it counted
  its one opening statement; `tests/test_round_trips.py`, direct and pooled, passes. No mark
  changes.
  (8) After review (2026-12-09): the mark's read made unable to fail (above), the client's
  bounds kept with one bound off, the migration's shape pinned, `LockExemption.statements` an
  `int`. Statement, row and shape baselines rewritten from a whole Postgres run
  (`MENDARI_LOCK_RATCHET=update`) came out unchanged (bytes: 1 and 17 of noise, kept); the
  check over the whole suite on Postgres: 96 sites, the most 5 (`[open: schema]`), nothing
  over, 13,062 passed (the one failure `test_dependabot_watches_every_manifest`, from an
  untracked worktree folder); `-m older` on Postgres 88 passed, 3 skipped.

### Batch 8: overload, one organization against another, connections

Statement 5's parts that this wave can hold, each a test that fails, run in a CI job of their own
(`load`, on Postgres, its minutes reported) and on demand through PgBouncer and at 1 and 5 ms:

- **Twice capacity.** The capacity is the bench's measured rate at the install's shape (one
  process, 28 callers, 0 ms) and at 8 callers over 2 processes at 1 ms. Offered at twice it for
  60 s: every answer a success or a `503` with `Retry-After` given within 100 ms of the request;
  `/api/live`, the review queue and a hold each answer under a stated time (proposed 500 ms at
  p99); decisions decided and not recorded: 0; the chain verifies; the lock's share of each
  second reported. Run first on `3646db54`, its result recorded (which of these fail there, and
  by how much), so that the test is known to measure what the wave changes.
- **One organization against another.** Both organizations' decisions go through the metered
  stub, so each record writes `usage_ledger`. Organization A offered at twice its share, B at a
  tenth of capacity: B's p99 within 20% (proposed) of B's p99 alone, in the same run's shape.
  Then a child process stopped (SIGSTOP) at the fail point after `add_usage`'s statement for
  A's row (today, A, the stub's provider type, `decision`) is sent, while the load runs: B's p99
  unmoved within the same margin, and A's decisions recorded, their records waiting for that
  row at most (d)'s bound (§2.7), which, the stopped child being the row's one writer outside
  the lock, is one statement's server time. Both parts are run first on `3646db54` and their
  figures recorded in the record: there the second fails (A's next record holds the chain's lock
  for the lock's bound waiting on the stopped child's uncommitted row, and B's p99 rises to at
  least that bound), which is what the batch changes; the first part's figure on `3646db54` is
  the baseline it is held against.
- **Connections.** A test computes, from the settings, the most connections each deployment
  shape opens, starting from ADR-0036's formula with §2.5's pool added (readers + writers +
  counters + unchained, a store, times the stores a process serves and the processes, plus the
  open's and the look-up's), and the load test fails above it, reading the pools' own figures
  in process (`psycopg_pool`'s `get_stats()`, the most connections each pool held) and, through
  PgBouncer, `SHOW CLIENTS` and `SHOW POOLS` (client connections, which count against the
  pooler's limit, not the server connections `pg_stat_activity` sees); sampling, which misses
  an open's short connection, is not used. `docs/` states the figure for the install and for the
  hosted service, against the database's and the pooler's limits.
- **A test of the source** that finds no wait without a limit (a pool's `connection()`, a
  queue's `get`, an event's or a condition's `wait`, an advisory lock, `time.sleep` outside
  `core/clock.py`), each found one bounded or named with why. A first search finds 7 to judge:
  `retrying.py:44` and `core/clock.py:109` (sleeps of a given length), `sandbox/fhir_workflow.py:50`
  and `:145` (the sandbox's), `providers/http.py:702` (`asking.wait()`, a pacing wait whose bound
  is the run's), and `hub/regression.py:167` and `:174` (`child.wait()`, bounded by a
  `threading.Timer` that kills the child): the test must recognise the last two forms as bounded
  or list them, not pass them by name alone.
- **Acceptance:** the tests above, and the bench's baseline rewritten from a run on a quiet
  machine, its rows gaining each organization's p99.
- **Batch 8 as built (2026-12-09):** (0) The job: `tests/support/load_job.py` (the driver;
  servers started as `mendari serve` through `tests/support/load_server.py`, which counts every
  psycopg connection in the process by its opener and each pool's `get_stats()`, and the
  sessions that held the chain's lock through `tests/support/round_trips.py`), open-loop load
  from spawned client processes (lag p99 2 to 4 ms), probes in a process of their own, both
  organizations through the metered stub; CI's job `load` (Postgres and PgBouncer started as
  `round-trips` starts them; `--shape two | two-5ms` and `--pooler` on a run by hand,
  `load_shape` and `load_pooler`, passed through the environment), its report in the job
  summary and kept as an artifact, about 2.5 minutes of load (the two parts' 60 s, their warm
  up and the servers' starts) plus the containers and `uv sync`. Its judgement is tested fast,
  each threshold failing a run that breaks it (`tests/test_load_job.py`, 22 tests).
  (1) **On `3646db54`** (`--tree` a scratch worktree, this tree's driver and stopped writer; the
  machine at load 6.4 to 6.9): twice the capacity, 391/s offered, 136/s served; **1,983 of
  15,286 refusals took over 100 ms** (a 503's p50 68 ms, p99 263 ms; successes p50 260, p99 476
  ms); the hold probe's p99 **830 ms**, over 500; the queue's 340 ms, liveness 6 ms; nothing
  unrecorded, the chain verified, the lock's share of a second 0.48 at the median (0.26 to
  0.53); 6 connections at most of 11. One organization against another: B alone p99 57 ms,
  beside A 146 ms; **with A's ledger row's writer stopped, the chain's lock was held 5.00 s**
  (its bound, waiting for the stopped row), **B's p99 15.0 s** and 283 of B's 391 refused, A
  recorded 903 decisions where it had 3,638. So both parts fail there, as the plan said.
  (2) **A defect the job showed, fixed** (`server/guard.py`, `server/capacity.py`): a refusal
  for want of a slot came after sign-in, whose look-up of the credential waited for a thread
  and a reader behind the work in the slots: 90 ms at the median on this branch before the fix
  (450 of 3,800 over 100 ms in a 15 s trial). The slot is now reserved before sign-in, on the
  event loop (`ModelWork.reserve`), and claimed for the organization sign-in names (`claim`;
  `cancel` gives back one never claimed); a request with an idempotency key takes its slot
  after sign-in as before. A first form (refusing before sign-in only while every slot was
  taken, without reserving) left 9 of 3,364 refusals over 100 ms (101 to 113 ms), each the race
  between the early check and the slot taken after sign-in; reserving closes it. Reserving
  alone made B meet the slots full (6 of 391 refused beside A, 4 with A stopped): A's requests
  beyond its share held reservations while they signed in. So the credential's last
  organization (`Seen`: a digest of the `Authorization` header, else the cookies, 4,096 kept,
  then forgotten whole) refuses work of an organization that holds its share with its
  reservations before it reserves; it only ever refuses, and `claim` holds the organization
  sign-in names to its share as before. Tests: `tests/test_capacity.py`
  (`test_while_every_slot_is_taken_work_is_refused_before_its_credential_is_looked_up`, seen
  failing with the guard reverted, 3 look-ups for 2; the reservations' and the hint's
  accounting). One answer changes: while every slot is taken, an unknown credential is told
  `503`, not `401`.
  (3) **On this branch, the figures** (all 60 s, `capacity` from `bench_chain.json`):
  install shape, direct, load 2.7 to 5.6: 391/s offered, **166/s served**, 9,961 successes
  (p50 166, p99 232 ms), 13,508 refusals (p50 2.5, **p99 13.8 ms, none over 100 ms**); probes
  p99: liveness 10 ms, queue 117 ms, **hold 204 ms**; pool wait p50 29, p99 44 ms; unrecorded
  0, the chain verified; **the lock's share of each second 0.744 at the median** (0.69 to
  0.78); connections at most 8 (readers 4, writers 2, counters 2, the unchained pool unused,
  the open's 0 during load) against 11. Through PgBouncer (transaction mode), load 4.3 to 5.0:
  166/s served, refusals p99 12.1 ms, none over 100 ms, hold 198 ms, queue 111 ms; `SHOW
  CLIENTS` at most 8 against 11, `SHOW POOLS` none waiting. Organizations (install, direct,
  load 5.6 to 4.9): **B alone p99 35 ms, beside A 125 ms, with A's writer stopped 125 ms**; B
  never refused; A at 223.5/s offered, 3,256 recorded in 20 s (p99 121 ms), 1,214 refused at
  its share; with the writer stopped (after 0.46 s) **the longest hold of the chain's lock 26
  ms**, A recorded 3,252 decisions; nothing unrecorded, the chain verified. Through PgBouncer:
  B 37.5 / 131 / 135 ms, longest hold 27 ms. Two processes, the database 1 ms away (load 4.7
  to 6.7): 437/s offered, 240/s served, refusals p99 22 ms, none over 100, lock share 0.92 at
  the median, **the hold probe 616 ms at p99, over 500** (queue 158, liveness 4): a hold is a
  chained write and waits its turn at a lock busy 92% of each second; not judged on a machine
  this loaded, and listed in the standard. The later [5 ms runs](e3-admission-fairness.md)
  cover both direct Postgres and PgBouncer, with default settings and 12 slots.
  (4) **Not held, reported** (`NOT_YET_HELD`): B's p99 beside A within 20% of B alone. A's
  share (16 of 28) bounds the slots it holds, not the queue it makes: one process serves its
  capacity with about 8 decisions at once, so every decision, B's too, queues behind A's.
  Before the fix B beside A was 190 ms, and the hint brought it to 125 ms; within 20% of 35 ms
  needs fair queuing between organizations or a smaller share, the owner's decision. The job
  prints it, and says so the day it holds.
  (5) **Connections** (`tests/support/connection_budget.py`, held by
  `tests/test_connection_budget.py`): a process opens `stores × (readers + writers + counters +
  unchained) + 1` (the open's own connection, one store at a time, closed before its pools
  open; the look-up of a cut commit reads on a reader, 0): 11, or 21 with the registry. The
  install 12 at most (one engine and the backup's one) against Postgres's 100; the hosted
  service 21 an instance, against Neon's pooler (PgBouncer, 10,000 clients) and the compute's
  `max_connections`. The guide states both, and a test holds it to the formula; a Postgres
  store asked for more sessions of every kind than its pools hold held 10 at most, the open's
  connection 1. (6) **Waits** (`tests/support/waits.py`, `tests/test_bounded_waits.py`): an ast
  walk over `src/mendari` finds each connection taken, queue `get`, `wait`, `acquire`, `join`,
  future `result`, a subprocess's wait, sleep and advisory lock; a bound is read from its code
  (a timeout that is not None, a non-blocking form, a `threading.Timer` started before the wait
  that kills the same process, a kill just before it, `lock_timeout` sent before an advisory
  lock), never from a name; 13 are listed with why (pacing sleeps, the watchdog's, the
  sandbox's, `parallel.py`'s, the guard's wait for a cancelled thread). The plan's seven: the
  two `child.wait()` in `hub/regression.py` found bounded by their Timer and their kill (and
  unbounded with the kill removed), the rest listed. Shown failing on a planted
  `threading.Event().wait()` and `time.sleep(1)` in `core/db.py`. (7) The bench's baseline is
  not rewritten: the machine's load stayed over 2 (1.3 to 6.9) for every run of this batch; it
  is the open item, with each organization's p99 its rows must gain. No mark changes.
- **Batch 8 after its two reviews (2026-12-09):** every finding fixed, each with a test.
  (a) **Keyed decisions were never measured, and failed** (the reviews' first finding):
  `mendari.client` keys every decision, and the guard reserved early only for unkeyed ones.
  With this driver (every other decision keyed) on the branch before the fix (85fa7079, 20 s,
  load 5.3): keyed refusals p50 142 ms, p99 177 ms, 100/s served. Now a keyed request reserves
  as any other and a replay gives its reservation back after sign-in (`test_while_every_slot_
  is_taken_work_is_refused_before_its_credential_is_looked_up`, with a counted `cancel`); while
  every slot is taken a replay of a known key is a 503 it may retry. (b) **Only API keys
  reserve early, and only once seen**: a credential `Seen` does not know (unknown, revoked, a
  session, an access token, a CDS JWT) takes its slot after sign-in, holding none while it is
  looked up, and is told 401 again (`test_credentials_no_key_s_hold_no_slot_while_they_are_
  looked_up`: with the guard as it was, 2 of 4 strangers took both slots and the signed-in
  organization was refused). The hint is kept for keys only, whose organization is fixed: a
  session switching organizations keeps its id and cookie, so a cookie-keyed hint went stale
  and refused under the old share for ever (`test_a_person_who_switched_organizations_is_not_
  refused_by_the_old_ones_share`, `test_only_an_api_key_is_kept_as_a_hint_of_its_organization`).
  (c) The job: every other decision keyed; a fourth phase, B beside a stream of credentials
  that are no key's at A's rate (each a 401 or a quick 503); B refused in any phase fails the
  run, outside `NOT_YET_HELD`, and B's p99 counts a refusal as never served (infinite); B's p99
  with the writer stopped held against B beside A by 20% or 250 ms, whichever is more (two
  reviewer runs at load 5 to 9 differed by 54 ms with the writer moving nothing; the base's
  stopped writer costs 15 s); each opener held to its own bound (the open's `direct` at most 1,
  each pool its size: three leaked connections, planted in a scratch tree, now fail it, 15 s,
  load 5.3); the harness fails as itself when it sends under 95% of the rate or 50 ms late at
  p99; PgBouncer never read fails the run; the budget from the servers' own settings; the orgs
  part honours `--shape` and watches PgBouncer; the hold and queue probes every 0.25 s (about
  240 answers in 60 s, so the p99 is not one sample's stall); the client processes' schedules
  shifted only where they offer (a pause shifted by a gap of a zero rate never began, and the
  strangers' second process offered for ever: found by the first run of the phase). The by-
  hand shapes run in `.github/workflows/load.yml` alone, which ci.yml's job `load` calls at the
  install's shape. A lock held longer on every write is left to the bench's `--check` in
  `round-trips`, said so in the standard. (d) Waits: aliased imports (`import time as t`, `from
  subprocess import run`, `from concurrent import futures`) resolved from the module's own
  imports, `_time.sleep` no longer passed by name; positional `True`/`None`/constants of `get`,
  `join`, `result`; `futures.wait` and `asyncio.wait` before any `wait`; a negative time,
  `float('inf')`, `math.inf`, `TIMEOUT_MAX`, a parameter defaulting to `None`, an attribute the
  module sets to `None` and a local from a function of the module that may return an endless
  value are no bound; a timer must be started on every path to the wait and not cancelled
  between. One site more is listed with why: `core/db.py`'s `pool.connection(timeout=waited)`,
  endless with `MENDARI_DB_CONNECT_WAIT_S=0` (14 listed). (e) Connections: the install is **23
  at most** (an operator's command, `mendari-site verify` or an upgrade's checks, runs in a
  one-off engine container beside the engine, counted as a process: 11 + 11 + the backup's 1),
  the hosted service 21 an instance, **20 through the pooled endpoint and 1 on the direct one**
  (`DATABASE_URL_UNPOOLED`) while a store opens.
  **Figures, all 60 s per part, this driver** (`r8sum` of each report):
  - *This branch, direct* (load 3.3 to 5.4): 391/s offered and sent (lag p99 2.4 ms), **124/s
    served**, 16,008 refusals p50 2.8, **p99 15 ms, none over 100** (keyed: p99 15 ms); probes
    p99 liveness 7 ms, queue 87 ms (233 answers), **hold 155 ms** (202); unrecorded 0, chain
    verified; lock share median **0.708** (0.66 to 0.75); 8 connections at most (readers 4,
    writers 2, counters 2, the open's 0 under load) of 11. Orgs: **B alone p99 52 ms, beside
    credentials no key's 51 ms, beside A 210 ms, A's writer stopped 202 ms**, never refused;
    3,352 strangers all 401; A 223.5/s offered and sent, 1,816 recorded with the writer stopped;
    **longest hold with it stopped 27 ms**; nothing unrecorded, chain verified. Isolation not
    held (210 against 52).
  - *This branch, PgBouncer* (load 4.7 to 7.0): 122/s served, refusals p99 14 ms, none over
    100; hold 175 ms, queue 106 ms; `SHOW CLIENTS` at most 8 of 11 (237 reads), none waiting.
    Orgs: B 58 / 42 / 199 / 198 ms, never refused, longest hold 30 ms.
  - *Two processes, 1 ms* (load 5.1 to 7.0): 437/s offered, 211/s served, refusals p99 8.5 ms;
    **hold 481 ms at p99** (114 answers), under 500 only just, lock share median 0.946.
  - *3646db54* (`--tree`, two runs, load 5.5 to 6.0 and 5.6 to 7.8): 151 and 154/s served;
    refusals p50 58 and 57 ms, **p99 95 and 86 ms: 81 and 4 over 100 ms** (101 to 118 ms). With
    the implementer's run (1,983 of 15,286 over, p99 263 ms, load 6.4 to 6.9) and the
    reviewer's (35, p99 86 ms, load 5.1 to 7.6): **the base's overload failure is the 100 ms
    tail of its refusals, marginal and unsteady** (4 to 1,983 over); its hold probe passed in
    three of four runs (252 and 278 ms here; 830 ms only in the implementer's single run), so
    the hold's failure there was not stable. **The orgs part fails there every time and by
    far**: with A's writer stopped the chain's lock held **5.00 s** (its bound), **B refused 284
    of 294** (p99 infinite; the ten served took 15 s), A recorded **0** (3,353 refused) in both
    runs; the reviewer's and the implementer's runs agree (5.00 s, 283 of 391 refused).
  - Served with half the decisions keyed is lower on this branch than on the base (124 against
    151/s; unkeyed, the implementer measured 166 against 136): a keyed decision costs more here.
    Not this batch's to change; an open item.
  - *Measured again before 0.4.2* (2026-12-09, the overload part, three runs each in turn, load
    2.9 to 6.5, half keyed): served **main (4ab719e4) 127.4, 126.5, 126.5/s; 0.4.1 90.3, 91.0,
    91.8; 3646db54 158.4, 158.8, 158.8**; the lock's share (median) 0.70, 0.38 and 0.49. Not
    noise: 0.4.2 serves 40% more than 0.4.1 and 20% less than the code before E3 with the
    database 0 ms away.
  - *Why* (2026-12-09, 30 s a run, each tree in turn, load 5 to 10): **not E3's writes, the
    keys.** `3646db54` reads no `Idempotency-Key` on a decision (ADR-0037 came in 0.4.0), so the
    half-keyed mix gives it less to do. **Unkeyed, the two serve alike**: 0.4.2 150.6 and 159.3/s,
    3646db54 149.7 and 159.8, and 0.4.2's p50 is lower (168 to 179 ms against 225 to 243). A first
    pair is left out (34.6 and 145.4/s: the machine's load rose to 22 in it). Compare trees from
    before and after 0.4.0 unkeyed only.
  - *What a key costs*: every decision keyed, 0.4.2 serves 104 to 106/s against 152 to 159
    unkeyed (three runs each), the server at 1.5 cores in both: some 4.5 ms more CPU a served
    decision. Tried on it, three runs each: no look-up before the slot 109 to 113/s; the
    reservation's commit not waited for on disk 102 to 103; six counters' connections for two 99
    to 104. So neither the disk nor the pool, and the look-up is what makes a resend safe.
    `_pg_sql` read each statement a character at a time in Python; as one expression, **keyed
    110.6, 106.6, 114.6/s against 104.5, 101.2, 106.8, unkeyed 156.8, 152.2, 160.6 against 148.9,
    153.5, 154.1**. The rest of a key's cost is its statements' and its middleware's own work.
  - *The refusal's bound* (0.4.2): the job failed on main's first run (4ab719e4), one refusal of
    some 11,000 at 108 ms on a shared runner, on the code whose PR run had none. At most one
    refusal in 1,000 may now take more than 100 ms, none more than 250; 3646db54 (35 to 58 of
    14,000) and 0.4.1 (18,000 of 18,050) still fail it, and each run reports its late ones.
  - *The hold probe, two answers* (2026-12-10): every figure of the hold probe above is a hold set
    and lifted, two requests timed as one against a bound of one answer. On a CI runner serving 57
    decisions a second (two of nine runs; the others 82 to 109) the pair took 460 and 531 ms at
    p99, the second failing a change to no server code. Each is now timed on its own and held to
    the same 500 ms, so the job allows a hold and its lift up to twice what it did together.
  - *Late refusals on CI's slower runners* (2026-12-14): a stall was found and removed, the
    server's full garbage collections. Whether it is what made CI's refusals late is
    undetermined, and what CI said speaks against it as the whole cause.
    **What CI said.** 103 `load` jobs that left a report, from the runs of ci.yml between
    2026-12-09 and 2026-12-14 (Eastern). 11 failed on late refusals in the overload part (15 to
    57 of some 12,000; the latest 112 to 206 ms), one of them on main (job 151383994396). They
    follow the runner more than the change: all 11 are among the 51 that served fewer than 78
    decisions a second. None of the 52 faster ones failed on them, though 5 had a few late
    refusals (1 to 7, up to 109 ms: jobs 151349039200, 149357823243, 148992294822, 151198004689,
    149397412413). In the failed runs the late ones of a client come one after another, each some
    10 ms quicker than the one before (147, 138, 130, 125, 118 ms): callers let go together at
    the end of one stall. The clients sent at most 1.0 ms late at p99, and liveness, which the
    event loop answers with no thread, took up to 118 ms in the same runs.
    **What stalls here.** A full collection holds the interpreter's lock while it walks every
    object it sees, and the event loop waits for all of it. The server made 4 or 5 in the 60 s,
    each walking the whole application. Measured by this driver on a shared Mac at load 78 to 98,
    the two trees in turn, as the CPU the collection took (its wall time there is the machine's):
    **42 to 62 ms each** on 7e2f5f27 (9 collections in two runs), under the job's 100 ms. No CI
    job has yet timed one.
    **Why that does not settle CI's cause.** Every server makes those collections, so if each
    took over 100 ms on a slow runner, every slow run would show it: a stall of 150 ms makes
    some 13 of 268 arrivals a second late. Most do not. Of the 51 slower runs 7 had no late
    refusal (jobs 152238912104 at 54.4 a second, 151324507475 at 57.2, 150597077363 at 60.5,
    151371554383 at 63.7, 148905505556 at 64.5, 152212057895 at 66.6 and 150588920117 at 77.4;
    the first and the sixth on main) and 27 had 1 to 3. So at those speeds a collection does not
    take that long as a rule. In the runs that failed, something else at least lengthened the
    stall, or was it: the runner's CPU taken by others, or the event loop's other waits for the
    lock. The collector can have been a part of it, and that too is an inference.
    **What was changed** (`cli.py` `_run_server`): what the start made is set aside (`gc.freeze`)
    before the server listens, and given back when it ends. The same collections then took
    **under 9 ms** (4.0 to 8.7, and 4 of 9 too short for the watch to keep, under 5 ms). What
    uvicorn's and the application's own start-up make after that is still walked. It admits,
    refuses and decides as before. `tests/test_server_collector.py` counts the objects a
    collection still walks, and fails without it. The hosted engine does not start through
    `mendari serve` (`server/vercel.py`) and is unchanged.
    **The measurement** (`tests/support/load_stalls.py`): the overload part reports the stalls of
    the server (collector and event loop), of each client and of the idle driver, with the CPU
    and, on Linux, the wait for one; and each late refusal's time before, inside and after the
    application, put down to every one of the runner, the server's collector, its loop and the
    client that covers half of it, or left undetermined. The runner's is the idle driver's late
    wake, which the server's own use of the CPUs can cause: it does not clear the server. The
    stalls are asked for again after the last answer, so that one still running when the load
    ends is counted. A failure says so in its own line. No bound moved, and nothing is retried.
    **Not settled.** CI's cause, and whether the job now holds on a slow runner: only CI's next
    runs say. On this Mac thousands of refusals were late in every run, before and after, nearly
    all behind the event loop's other waits (28 threads of work and the machine's load), so no
    figure here says the 100 ms is met.
  - *The first second of an overload* (2026-12-15): in a reproduction, opening the
    callers' connections beforehand took away most of the first second's late refusals, but their
    number does not simply follow the connections opened in it, and a part is not explained. No
    fix tried was shown to hold, so the server is unchanged; CI's cause is open, for its next
    reports.
    **What CI said.** The first run with the stall report (job 152326647002) failed on 33 late
    refusals, the latest 125.8 ms, all put down to the server's loop. The five latest were sent
    0.44 to 0.69 s after the overload began. The client's 288 callers each keep a connection and
    take turns, the warm-up's hundred requests open a hundred, and so the other 188 are opened
    in about the first 0.7 s: a property of the job a real burst of callers shares.
    **How it was measured.** The job's overload part in a Linux container (Python 3.12, four
    of the Mac's CPUs), Postgres the shared test container with
    `synchronous_commit` off for these sessions, 5 s a run, the arms in turn. The Mac was at load
    36 to 108 and the server decided 3 to 33 a second where CI's did 52: the arms can be compared,
    no figure is CI's. Medians over the runs, in the first second:

    | runs each | arm | refusal p50 | p99 | late | connections opened |
    |---|---|---|---|---|---|
    | 12 | as it is | 19.5 ms | 126.5 ms | 11.5 | 158.5 |
    | 12 | each caller's connection opened before the load | 11 ms | 38 ms | 0 | 43.5 |
    | 12 | 1.2 s at the full rate in the warm-up | 11 ms | 99 ms | 2 | 8 |
    | 12 | switch interval 1 ms, not 5 | 29.5 ms | 161.5 ms | 27.5 | 152.5 |
    | 10 | as it is (a second series) | 34.5 ms | 198.5 ms | 61.5 | 163 |
    | 10 | the accepting task started eagerly | 45.5 ms | 219 ms | 68 | 160.5 |
    | 10 | that and uvicorn's request task | 43.5 ms | 190 ms | 78 | 165.5 |
    | 10 | as it is (a third series) | 174 ms | 343 ms | 138 | 165 |
    | 10 | uvloop and httptools | 36 ms | 186.5 ms | 39 | 163 |

    Run by run: as it is 1 of 12 runs had no late
    refusal in its first second, with the connections opened
    before it 9 of 12 (some had been closed again, idle past uvicorn's 5 s). An arm is compared
    only with the unchanged one of its own series: that one's median went from 11.5 late to 61.5
    to 138 between the series, which is more than most arms differ by.
    **What that separates.** (c), the burst of new connections: a part of it here, not shown to be
    all. Opening them beforehand took the median from 11.5 late to none. asyncio takes a new
    connection up over several turns of its loop before its request is read, and under load each
    turn waits for the others' work and for the interpreter's lock; the loop's CPU for a
    refusal on one was also more (1.3 to 2.0 ms against 1.0 to 1.2 on an open connection, the
    real application alone in the container). But the arm that opened the fewest in that second
    (8, after the full rate in the warm-up) had a p99 of 99 ms and 2 late, worse than the 38 ms
    and none of the arm that still opened 43.5. So the lateness does not follow the number
    opened, and what made the rest of it was not found. (b), work done once: not shown to
    matter. Opening the connections alone, with nothing else warmed, left none late at the
    median, and the full burst before it, which warms more, did worse than that. (a), the
    switch interval: a shorter one did not help the server (nor with the
    interval alternated every 2 s inside one run), though it did help a toy server
    beside threads that only compute, at up to 17% of their work.
    **What was not done.** uvloop with httptools is the one change that looked better: in the
    seconds after the first, late refusals were fewer in 9 of 10 pairs (28.5 a second against
    120.5 at the median), and the loop's CPU for a refusal fell by about a quarter to a third.
    In the first second it was better in 6 of 10 only, and it is two compiled dependencies and
    another HTTP parser in front of everything: a decision of its own, to be measured on CI's
    runners first.
    **The report** now counts the late refusals of each second and how many of them, and of all
    refusals, opened their connection, and gives the loop's late ticks second by second: how
    late, the span each was measured over (its 10 ms of sleep too), and the CPU and the wait for
    one in that span, unknown where the system does not say. No bound, rate or schedule of the
    job moved.
  The whole suite on Postgres under `MENDARI_LOCK_RATCHET=check` (`-n 6`, 16:12 to 16:24, load
  4.4 rising to 17.8 from other work): every test passed but
  `test_dependabot_watches_every_manifest`, which fails only here (it walks another task's
  untracked `.claude/worktrees/`); the ratchet held. The bench's baseline is not rewritten:
  the machine was never under 2 for a run (3.2 to 19 through the afternoon).

### End of the offered load (2026-12-16 UTC)

The [failed install run](https://github.com/mendari-hq/mendari/actions/runs/49727452454/job/153185471493)
on `75309b44` sent 268.2 decisions/s for 60 seconds. All 4,588 successes
were recorded. Of 11,504 refusals with retry advice, 12 took over 100 ms.
The limit allowed 11. Eleven late replies clustered around a 154.1 ms loop
stall at 16.98 s. The slowest took 130.2 ms, including 129.4 ms before the
application saw the request. The loop had 23.6 ms of CPU and 2 ms waiting
for CPU across that tick, with no measured collector pause. Its cause is
still open. The report now includes the whole process's CPU for the worst
ticks. Other threads can use CPU concurrently. The figure alone cannot
establish what blocked the event loop.

One late refusal was in the last second. The final loop tick was late by
78.9, 102.3 and 60.9 ms in three successive CI runs of the same service code.
Each idle caller closed its socket as soon as it saw the end of the schedule
while others still timed responses. The [regression tests](../../tests/test_load_job.py)
reproduce this ordering. Client processes now keep idle sockets until all
callers in that stream have read their final responses. Transport failures
still close their own connections immediately. A failed drain fails the run.
No arrival, latency, retry, connection or isolation threshold changed.

A local comparison on a shared Mac at the same offer, using disposable
Postgres 16.16, showed a 76.3 ms late tick at the end. Delaying the report
request by 750 ms left a 53.8 ms late tick at the original boundary.
Delaying only client teardown by 750 ms in a separate trial removed that
late tick. The implementation waits on completion and adds no fixed delay.
Two runs with that change each answered all 16,092 calls in the measured
window. They returned 9,649 and 9,680 refusals respectively, with none late.
Both verified the chain and all successful decisions. In each run the separate
tenant p99 check still exceeded its 20% margin. These trials show a source of
interference at the boundary. They cannot explain the mid-run stall or
establish a service latency guarantee.

### CPU placement in the install load job (2026-12-16 UTC)

Two successive commits differed only in a canonical JSON property test.
The [first run](https://github.com/mendari-hq/mendari/actions/runs/49730867410/job/153196633286)
met the overload limits. The [next run](https://github.com/mendari-hq/mendari/actions/runs/49737920067/job/153219568721)
served 50.2 decisions/s and missed both limits. Of 13,079 refusals, 89 took
over 100 ms, 88 in the first second, 87 on new connections. At the slowest
refusal the application saw the request after 180.4 of its 181.8 ms. All
three clients kept up with the schedule. Queue p99 reached 530.4 ms. The
audit chain verified and every successful decision was present.

The [site installation](../../docs/guides/install-at-your-site.md#before-you-start)
specifies a Linux machine with two CPUs. For `install`, CI assigns the engine,
Postgres and PgBouncer to the same two logical CPUs and runs the synthetic
agent and callers on the remaining CPUs. If the runner has only two they
share those two. The job verifies the configured database masks, reads
back the driver's affinity and checks the server's actual affinity at every
sample. The JSON report and summary name the CPU ids. This controls placement
only. It cannot guarantee a dedicated host or a minimum share of CPU time.

Select `runner_cpus` on a manual run of the load workflow to repeat the
original unpinned control. A pull request cannot select this option.
The equivalent local control is
`python -m tests.support.load_job --part overload --part orgs --shape install --baseline tests/baselines/bench_chain_ci.json`
on the disposable test server with `MENDARI_TEST_LOAD_CPUS` unset and no
container CPU restrictions. The two-process shapes keep their placement.
There is no warm-connection exception, retry, rate reduction or change to
the service's own concurrency, admission or logging. Keep this placement
visible when comparing reports from different revisions.

The local trials used Linux arm64, Python 3.12.15, PostgreSQL 16.16 and the
same 268.2 requests/s for 60 seconds. Reversing the two pairs of CPUs put
the server first on 0 and 1, then on 2 and 3. The processes reported their
actual masks. Both trials verified every successful decision. These are
individual development measurements on a shared Mac.

| CPU arrangement | Decisions/s | Late refusals | Queue p99 (ms) |
| --- | ---: | ---: | ---: |
| All four available to the whole job | 120.2 | 0 | 118.1 |
| Two for the site, two for the driver | 166.4 | 0 | 72.9 |
| Same, pairs reversed | 163.2 | 0 | 84.3 |
| Additional 0.75 CPU quota on engine and driver together, sharing two CPUs | 92.2 | 66 | 418.9 |
| Same quota, separate CPU pairs | 85.3 | 11 | 308.3 |

Both quota trials failed the refusal limit. The split trial had 10,974
refusals, which allowed 10 late ones. CPU starvation remains a risk.
The two unthrottled split tests also disagreed on cross-tenant isolation.
The smaller caller's p99 was 23.54 ms alone and 21.75 ms beside the busy
one in the first trial, then 23.67 ms alone and 34.47 ms beside it. Keep
the 20% target open. Do not infer a production capacity or a causal
explanation for every prior stall from this comparison.

Two more trials used the workflow's placement code and the capacity
baseline for each route. Direct Postgres served 9,988 requests and refused
6,104 at 268.2 offered per second. PgBouncer served 9,950 and refused
5,457 at 256.8 offered per second. Both met the refusal limit. Queue p99
was 84.0 and 70.7 ms respectively. The chains verified with no missing
decisions. In the organization trials the smaller caller's p99 rose from
22.6 to 69.2 ms directly and from 24.8 to 77.0 ms through PgBouncer.
Both missed the separate, report-only isolation target.

### Cold connections and idle connections (2026-12-16 UTC)

The [Wave 7 job](https://github.com/mendari-hq/mendari/actions/runs/49747331351/job/153250236376)
and [its merge](https://github.com/mendari-hq/mendari/actions/runs/49760350014/job/153293439615)
recorded zero late refusals among 9,536 and 11,389 respectively.
Changing only the coverage minimums produced this pair of results on
the same GitHub test merge, `4bbad55`. Both used CPUs 0 and 1 for the site
and 2 and 3 for the driver, at 268.2 requests per second for 60 seconds.

| Install job | Decisions/s | Refusals | Over 100 ms | Queue p99 (ms) |
| --- | ---: | ---: | ---: | ---: |
| [Original](https://github.com/mendari-hq/mendari/actions/runs/49774439220/job/153341218637) | 68.5 | 11,981 | 42 | 373.2 |
| [Single repeat](https://github.com/mendari-hq/mendari/actions/runs/49774439220/job/153389290246) | 99.0 | 10,155 | 0 | 134.7 |

The first run allowed 11 late refusals. All 42 occurred on new connections
within the first second and overlapped event-loop stalls. The slowest took
137.8 ms, of which 135.6 ms elapsed before the application saw the request.
All four chains verified with every successful decision recorded. The
repeat shows variability. The first-second miss remains unexplained.

The [separate routing experiment](e3-trials/routing-experiment.md#four-routing-comparisons-on-the-052-tag)
concerns reuse **after** a complete response. Checking for closed sockets
before reuse in that experiment cannot resolve a delay on a first connection.
The ordinary install job retains its cold connections and all its limits.

### A blind interval in the stall observer (2026-12-16 UTC)

In [a coverage run](https://github.com/mendari-hq/mendari/actions/runs/49875142409/job/153695965268)
the test paused the server for at least 200 ms and saw a longest late tick of
33 ms. The log alone cannot locate the pause inside the observer. A deterministic
test reproduced a blind interval. Suspending a tick inside its scheduler sample
for 250 ms lost the entire interval, both on the loop and on the client thread.
The monitor set the deadline after returning from the sample.

The first deadline now starts when the watch is requested. Each subsequent
deadline starts at the preceding wake time, before recording diagnostics.
Only the rest of the 10 ms tick is slept. A 250 ms interval produces one tick
240 ms late, with no catch-up burst. The real two-process test still requires
each pause to register at least 100 ms late. No refusal deadline, queue
threshold, placement rule or server setting changes. This fixes attribution
and does not explain the earlier cold-connection result.

### Cold-connection repeats and the SQL observer (2026-12-16 UTC)

The [first GitHub run](https://github.com/mendari-hq/mendari/actions/runs/49887325262/job/153738885004)
and [one unchanged repeat](https://github.com/mendari-hq/mendari/actions/runs/49887325262/job/153795348428)
at test merge `c8d553a` missed the 100 ms refusal deadline 38 and 103 times.
Every late response came on a new connection in the first second. The
worst took 131.0 ms and 134.9 ms. Respectively 128.5 and 133.2 ms passed
before the application saw the request. The observer attributed at least
half the time in each late response to event-loop delay. These figures
cannot identify the specific cause of that delay.

The [40 local measurements and both CI failures](e3-trials/results/cold-refusals-2026-12-16.json)
keep the original traffic and thresholds. Each local invocation ran
`tests.support.load_job --part overload --shape install --seconds 60`
with the CI chain baseline, direct PostgreSQL 16.16, synthetic data and
268.2 requests/s. Linux ARM64 placed the engine and database on CPUs
0 and 1 and the callers and synthetic agent on 2 and 3. The additional
quota applied to the engine and driver together. PostgreSQL remained
on the same two CPUs. These are local diagnostics, separate from CI.

| Local variant | Default CPU allocation, passes | Median decisions/s | 0.75 CPU quota, passes | Median decisions/s |
| --- | ---: | ---: | ---: | ---: |
| Base `d0c72722` | 5/5 | 164.8 | 3/5 | 78.7 |
| Replay `6cc19525` | 5/5 | 165.2 | 4/5 | 78.6 |
| Replay with `MENDARI_MAX_DECISIONS=12` | 5/5 | 173.4 | 4/5 | 83.5 |

Each median includes all five trials. In quota block 2 the base run
missed the caller deadline too, with 1,685 ms p99 lag. Keep it as a
failed measurement. All 40 local chains verified with no missing
successful decisions. A lower slot limit still missed the deadline.
No concurrency or routing default changes follow from this comparison.

For the remaining ten runs, alternate the order within five pairs under
the same 0.75 quota. Both arms run `6cc19525`. Only the test observer's
SQL classification changes. It can now reuse a statement's shape and
write list by digest. The map holds at most 256 entries. Parameter
sizes, returned rows, physical calls, waits and lock timings are still
measured per execution. The CPU cost of parsing SQL under the lock was
part of the observed workload. Median throughput was 92.8 decisions/s
with the former observer and 96.3 with reuse. The latter was higher in
each pair. All ten passed. The original observer saw ten late refusals
in one run, within that run's tolerance. The revised observer saw none.
This measures test overhead and does not establish production latency.

The [later reading](e3-trials/load-diagnostics.md#late-refusals-in-the-first-second-2026-12-16)
of eight CI reports, the observer without statement analysis and the next experiment are in the
load diagnostics note.

## 6. What it costs

- **The suite.** The run for §1.2, the whole suite on Postgres with `-n 6`: 9 min 5 s on this machine at load 15 to 24 (§1.2). Each batch
  needs such a run to lower the ratchet; CI already runs one (`round-trips`, 60 minutes'
  allowance). Batch 8's job adds about 3 minutes a run (60 s for each of the two loads, the
  rest starting servers), more at 1 and 5 ms, which run on demand.
- **Tests added.** About 10 files: the property tests per site carry today's code as their
  reference (ADR-0033's pattern), the largest part of the work; for 98 sites, a reference per
  module, not per site, where the module's sites share their helpers.
- **The simulator's seeds** move with each batch that changes a session's hand-over points:
  finding them again took ADR-0033's build a search of 400 to 1,500 seeds a fault.
- **Round trips** fall outside the lock for reading sessions (§2.11); D3 adds none, and saves
  `add_usage`'s separate `COMMIT` trip. A commit's cost (`c`) is unchanged: D3 adds no commit.
- **Connections:** ADR-0036's `counters` (2) and §2.5's `unchained` (2, held only while used)
  add to each store: at most 10 a store, 20 with the registry, times the instances; batch 8
  tests the total. ADR-0037's reservations run on `counters` (§2.5), and its phase 2 sizes that
  pool starting from this budget.
- **Rebases:** batches 4, 5 and 6 merged in order, each rebase a whole-suite Postgres run (about
  9 minutes here) and the seed search again.
- **A release more:** §2.5's rollout ships the ten sites' change over two releases (batch 3,
  batch 3b).
- **Data:** none in production; the load tests run on synthetic organizations, seeded per run.

## 7. What is not settled here, and needs evidence from outside this machine

- **The hosted pooler (Neon):** T7's check after idle and stage 1's own `scripts/trial_pooler.py`
  ran on 2026-12-08 on a throwaway preview branch of the hosted project (0.25 CU, default
  suspend), deleted afterwards, and both passed (`e3-trials/results/t7_hosted.jsonl`,
  `trial_pooler_hosted.txt`): after 330 s idle with the compute suspended the check found the
  dead connection and the first trip took one try (76 ms); without the check the first trip
  failed (SSL closed) and needed a second; of two writes cut after their send, the committed
  one was looked up and not tried again, the one in progress was found aborted and tried again,
  three counted. T1's pipelined opening (`t1_opening.py --hosted`, one round trip proven by
  time) passed there the same day on a second throwaway branch (`results/t1_hosted.jsonl`): a
  lone trip about 24 ms, the opening with 1 to 6 reads 24.6 to 26.1 ms straight and 25.0 ms
  through the pooler (two trips would be 48 or more); one server pid from `BEGIN` to `COMMIT`
  over 640 sessions of 16 callers through the pooler; `lock_timeout` and `NOWAIT` abort the rest
  and leave the connection clean; a lock held 400 ms reads as 399 to 407 ms.
- **What a commit costs where commits are paid** (`c`, ADR-0033 point 5): a Linux host's durable
  disk and a Neon branch. It decides D1's alternative and group commit, not this plan's shape.
- **How many requests one instance of the hosted service serves at once** (Fluid Compute), which
  sets the hosted service's connection total in batch 8; measured with the owner's approval and
  synthetic data, never on production.
- **The hosted database's connection limit and its pooler's** for the plan and size in use.
- **The lock's share at the hosted service's peak**, from the access line's `lock_held_ms`
  (ADR-0033) through the deployment's log drain: the owner's.
- **E4 and E7's own records,** which this plan leaves room for and does not write.
- **The byte quota's exact form** (§2.6): a running total per organization, a table and a mark,
  left to the first release that raises the engine's mark for another reason; until then the
  record states the overshoot bound.

## Review

An independent design review in three lenses (chain integrity, cost and measurement, across the
waves) kept 33 findings after adversarial verification; several lenses found the same issue.
Each was checked again against the code at `3646db54` before it was resolved. The lenses'
findings are named by lens and index: CI (chain integrity) 0 to 9, CM (cost and measurement) 0
to 10, CW (across the waves) 0 to 11. One line an issue, its findings, and what was done.

| # | Findings | Severity | Disposition |
|---|---|---|---|
| 1 | CI-0 | important | Fixed, §2.6: the registry's archive is not written before the lock where a version names its hash (a takedown stays taken down); the reader-side checks run first; a refused publish removes its archive by a conditional delete; a crash's archive by a new operator's command; T4 and batch 3 test refused-publish and delete-then-republish |
| 2 | CI-1, CM-6 | important | Fixed, §2.6: both store quotas, existence and PHI refusals checked on a reader before the blob is written, so a refused request leaves nothing; the byte quota's overshoot from an organization's own concurrent uploads stated; `purge`'s orphan part scheduled; T4 and batch 3 test that refused uploads leave no bytes |
| 3 | CI-2 (SQLite), CM-1, CW-4 | important | Fixed, §2.5: `Backend.unchained()`, one `BEGIN IMMEDIATE` on SQLite and one transaction on a fourth pool, `unchained` (2, `min_size` 0, the connection's wait), on Postgres; `counters` stays for one-row counters, ADR-0036 amended by name; budget 10 a store, 20 with the registry; T4 measures counters' and readers' p99 during uploads |
| 4 | CI-2 (`capability_since`) | important | Fixed, §2.5: it stays exclusive (no row to lock, once a version change) and converts as §2.1; batch 4 adds the two-process test |
| 5 | CI-3, CW-6 (inventory) | important | Fixed, §1.2 and §2.7: `create_round` added to the `usage_ledger` sites; W's inventory built from the source with `ast`, transitively, not from runs or from ADR-0036's prose; batch 1's seen-to-fail case is that branch |
| 6 | CI-4, CM-2, CW-6 (failure path, cost) | important | Fixed, D3 rewritten: usage stays in the record's write (every failure path today's, a test each), and its writers outside the lock send it with their `COMMIT` in one trip (W's (d)), cuts resolved by the look-up, busy ones `calls_unkept`; no commit or trip added; the rejected alternatives, the first draft's included, with why; fits ADR-0036's correction (a) and ADR-0037's unfenced usage; a metered scenario in `round_trips.json` and the bench |
| 7 | CI-5 (both or neither), CW-5 | important | Fixed, §2.11 and D5: D5 is for reading sessions only; the counters keep their trips, so `consume_call`'s rollback holds |
| 8 | CI-5 (dead connection), CM-7 | important | Fixed, §2.11: the check is skipped only where the first trip commits nothing; a write sent with its commit is always checked and resolved by the look-up after a cut; T7 cuts one |
| 9 | CI-6 | important | Fixed, §2.1: `arrived` read before the lock and `granted` after it in the pipeline; T1 and batch 2 hold a 400 ms wait as read |
| 10 | CI-7, CM-0, CW-0, CW-1 | important | Fixed: the record is ADR-0038; §2.2 gains the guard write (ADR-0037's `WHERE EXISTS` fence) and its answer (a `409` or a replay, never a 500); §2.9 adopts ADR-0037's stops in the opening, `propose_action`'s form and the one-write reservation; the E4 tables under W's (d); the invariants restate the ratchet against ADR-0037's named rises |
| 11 | CW-2 | important | Fixed, §2.9 and §5: ADR-0037's phase 1 needs no rework (the literal path kept) and merges before batch 4's `_review` and `_governance`; the later pull request re-finds the seeds; invariants stated against the marks current at each batch |
| 12 | CI-8, CM-3, CW-7 (bytes) | important | Fixed, §2.6 and §2.8: the record, a dataset and a round's items named as exemptions of "bytes before the lock", each bounded from its settings and tested at its largest; the record's hold stated; a rotation batch takes one row at least and sends new values only (§2.3); bounds enforced at run time, not only from the suite |
| 13 | CM-4, CW-7 (parameters) | important | Fixed, §2.2: at most 32,766 parameters a statement, refused when built; `purge` batched by 1,000 keys a session, with a 70,000-orphan test in batch 5 |
| 14 | CM-5 | important | Fixed, §2.1, §2.6 and batch 1: every opening read keyed and bounded; the scans move before the lock; rows returned and `read - granted` recorded per site |
| 15 | CM-8 | important | Fixed, §2.7 and batch 8: the row named (`usage_ledger`, today, A, the stub's provider type, `decision`), driven by a metered stub, the stop placed after the statement is sent, seen to fail on `3646db54`; the overload test run there first; connections from the pools' stats and PgBouncer's `SHOW CLIENTS`, not sampled |
| 16 | CI-9, CM-9, CW-9 | nit | Fixed, §1.2 and §2.5: the stated reason was false; `record_checkpoint` leaves the lock with the others, the day's row locked; ADR-0036's inventory line for `checkpoint_statements` handed to its build as a correction |
| 17 | CM-10 | nit | Fixed: the instrument and its reader kept in `notes/plans/e3-shapes/`, the reader printing each shape's most per site and the same-table sites (since batch 1 the lock's ratchet does both, `tests/baselines/lock_shapes.json` and the report's same-table list, `tests/lock_ratchet.py`, `same_table`, and the folder is removed); §1.2 lists the eight, `assign` among them, each planned with T3's answer |
| 18 | CW-3 | important | Fixed, §2.5 "Rollout" and batch 3b: two releases, the row locks and predicates first under the lock, the lock dropped in the next; a side-by-side test of N and N+1; the case of a release older than N named in the upgrade notes |
| 19 | CW-8 | important | Fixed, §4 and D1: T8 (a sequencer with two writers committing out of order) and T9 (100,000 events hashed both ways) added; D1 decided only with their figures |
| 20 | CW-10 | nit | Fixed, §5 and §6: batches 4, 5 and 6 merge in order, each rebased with its baselines and seeds made again; the cost stated |
| 21 | CW-11 | nit | Fixed, §1.3, §6 and batch 8: ADR-0036's stated budget quoted, batch 8 starts from its formula with the `unchained` pool added |

**The re-check.** A second, independent pass over the revised plan found 18 of the 21 issues
resolved, three in part (1, 2 and 10), and opened findings A to H: three important, five nits,
each verified against the code of this branch (`hub/registry.py`'s `publish` and `delete`,
`core/audit/_usage.py`, `core/db.py`, `core/written.py`), against ADR-0037 at `dabb476c` and
against ADR-0036 as built (`session(counter=True)`, `atomic()`, `Bounds.counters` 2,
`counter_connect_s`) before it was fixed.

| # | From | Severity | Disposition |
|---|---|---|---|
| A | 1 (CI-0) | important | Fixed, §2.6: a refused publish's archive is removed under the registry's lock, as the refused session's own write, with `delete()`'s predicate (no version that is not deleted needs it), read keyed through the one version row the archive names; `purge-archives` is exclusive, by the same predicate; the opening's present-or-missing check and its one retry order both against other publishes; T4 and batch 3 force both races (two publishes of one archive in either order; a republish past the reader check after a takedown) and `purge-archives` against a publish |
| B | 10 (CI-7) | important | Fixed, §2.2: on SQLite a short guard count runs the writes the guard does not condition (usage) and then `COMMIT`s, as Postgres does with the same list, so a fenced claimant's usage is kept on both and the ledger and the daily budget agree; batch 2's guard test checks the usage row on both |
| C | 2 (CI-1, CM-6) | important | Fixed, §2.6: the overshoot bound restated, (k − 1) × the archive limit with k an organization's uploads between the reader check and the commit, limited by server concurrency (`MENDARI_THREADS`, 40 a process) × processes or instances, narrowed by `MAX_PENDING_UPLOADS` for parted archives and by the daily `store_uploads` quota where set; about 1.2 GiB at the install's defaults; chosen over an exact per-organization check, which needs a table and a mark, and left to the next release that raises the mark (§7); in the record and `docs/` |
| D | new | nit | Fixed, §2.7 (d), §2.9, D3, batch 8: the wait under the lock for a (d) row is at most the row's writers in flight × the statement bound, at most (`counters` + `unchained`) × the instances writers; the SIGSTOP case, one writer, holds one statement's bound |
| E | new | nit | Fixed, §2.5 and batches 3 and 3b: release N's new row locks under the chain's lock are `FOR UPDATE NOWAIT` (`StoreBusy("row")`, retried), so N+1's unchained sessions holding them across client round trips never stall chained writes in the overlap; N+1 waits for N's short sessions, not the reverse |
| F | beside 10 | nit | Fixed, §2.5, §2.7, §2.9 and §6: ADR-0037's reservation, takeover and release take `counters` (one autocommit row each), not `unchained`; ADR-0037's phase 2 sizes it starting from E3's budget; ADR-0037 names the pool in the same words (its §2 point 4, a separate commit on its branch) |
| G | beside 10 | nit | Fixed, §2.2: one allowance to "no write reads another write's table": the guard's own predicate may read the table of a write it conditions (ADR-0037's parts), one snapshot on Postgres and the guard first on SQLite; any other such read refused when built; batch 2 tests both |
| H | new | nit | Fixed, §2.8: the record's hold stated from the sealed bound (the 4 MiB figures × the sealing's expansion, plus the notes' bound), the 0.34 s figure labelled as before sealing |

**Batch 2b, after the review.** ADR-0038's D1 added batch 2b (§5) from the trials, after this
plan's review. Its own design review, in two lenses (I: chain integrity; CY: cost and yield),
each finding verified adversarially, approved it with corrections and kept twelve findings. Each
was checked again against the code of this branch (`core/clock.py`'s `chain_timestamp` and
`_instant`, `core/audit/_decisions.py`'s `_write` and `_stops_moved`, `core/audit/_write.py`'s
`stop_reads`, `core/audit/_order.py`, `core/db.py`'s pools and `_lock_timed`,
`scripts/bench_chain.py`, `tests/baselines/bench_chain.json`) and against Postgres 16.16 and
Python 3.12 (every time case of I-1 tried both ways), and T6 was run again as the engine runs it
(CY-1). Batch 2b's design stands corrected in §5; on the figures, it is **parked behind a
trigger** (CY-5).

| # | From | Severity | Disposition |
|---|---|---|---|
| I-1 | integrity | important | Fixed, §5 batch 2b point 2: one head-time grammar (`Z` or `±HH:MM`, offset hour at most 15, at most 6 fractional digits, `T`, seconds 00 to 59) in front of `clock._instant` and in the statement, a deliberate narrowing of stage 1 for heads no release writes (each released writer's form checked, 0.1.2 included); the cast under a `CASE` branch only; `22007`, `22008` and `22009` (now unreachable but mapped) answered by one try in stage 1's form, which raises `ChainHeadUnreadable` naming the seq; the reviewer's four cases confirmed on Postgres 16.16 and Python 3.12.12 and listed in the property test on both forms |
| I-2 | integrity | important | Fixed, point 3: the refusal text carries typed ids the store made (hold and approval `[0-9a-f]{16}`, unvouched 0 or 1, the head's seq, the protection mode), each checked in SQL against its form, an id out of form carried as `?` and answered by stage 1's form; parsed into `StopsMoved`, `ChainHeadUnreadable` or the protection error, no round trip added; ADR-0038 point 2's rule amended to "never a value a request supplied" |
| I-3 | integrity | important | Fixed, point 4: the epoch is conditional chain content, not a refusal: the marking row is hashed only `WHERE NOT EXISTS` the mark, numbered after the condition; the settings insert takes it too; counts admit (0, n) or (1, n + 1) together; the statement returns whether it marked; `epoch` removed from the refusals in ADR-0038 point 2; three property cases (marked, unmarked, marked by another process meanwhile) |
| I-4 | integrity | important | Fixed, point 6: the expiry parsed as `_decisions._instant` (a cast to `timestamptz` with an offset, else `::timestamp AT TIME ZONE 'UTC'`), the top by text then compared, kept exactly; an expiry outside its grammar is `undecided` (stage 1's form), never `head_time`; "the one cast" corrected to two; property cases with and without offset, mixed, exactly at the stamp, a session `TimeZone` not UTC, `check_stop_order` over the result |
| I-5 | integrity | nit | Fixed, point 7: one `CASE` in stage 1's order (`undecided`, `phi`, `retired`, `head_time`, `stop`); property cases with two facts at once |
| I-6 | integrity | important | Fixed, Acceptance: the generator builds `Prepared` from real `DecisionResult`s over what 2b changes (PHI modes, requester, 0 to `_APPEND_BATCH` events, epoch and stamp branches, stops, seq order) and writes the same object through both forms; a `$now` parameter apart from the override; every row of the six tables compared, straight and pooled; hashed fields checked ASCII at run time before the pipeline is sent (point 12), the property test confirming it; a seeded generator |
| I-7 | integrity | nit | Fixed, Acceptance: the bench runs `AuditStore.verify` and `check_stop_order` after every shape of the A/B and fails the gate on any finding |
| CY-1 | cost and yield | important | Fixed, with figures: T6 run again with `prepare_threshold=None` (databases `rv2b_*`, straight and through PgBouncer), with a fourth form carrying the statement's real parts; ADR-0038's T6 figures restated as prepared and the new ones given beside them (ADR-0038, "T6 again"); the statement is one fixed text with arrays (point 1); explicit preparation decided at build time on the deployment's route (point 8) |
| CY-2 | cost and yield | important | Fixed, Acceptance: a paired, interleaved A/B, at least 5 pairs, void pairs by `SLOWER_PATH`; a shape where the lock binds (4 x 16 at 1 and 5 ms, stage 1's share 0.85 or more in the same run) with the threshold 1 + max(0.10, the arms' spread); non-inferiority at every existing shape within its own tolerance; nothing expected at 1 or 2 processes, stated |
| CY-3 | cost and yield | important | Fixed, Acceptance: the install's shape defined as non-inferiority on paired runs (median ratio and p95 within max(10%, the spread)), with the expected outcome stated (rate level, the server's hold shorter than stage 1's as built) |
| CY-4 | cost and yield | important | Fixed, point 9: `arrived`, `granted` and `ended` read at the server in the pipeline and reported through `_lock_timed` under the same kind; the access line, group commit's trigger and the bench read the same figures; a 2b case in `tests/test_lock_times.py` |
| CY-5 | cost and yield | important | Fixed: the yield stated per shape (about nothing at the install and at 1 or 2 processes; a ceiling of about 1000 / (h + c) where the lock binds); **batch 2b parked behind ADR-0033 point 5's trigger** (its condition 2, with c measured, condition 4), weighed then against group commit; mark-neutral, so a rollback is a release with no migration |
| R-1 | re-check | important | Fixed: the evidence moved into the tree, `notes/plans/e3-trials/t6_unprepared.py` (its SPDX line added, no local path) with `results/t6u.jsonl` and `results/t6u_reps.jsonl`; the prepared lone caller run again (`RV2B_PREPARE=5 ... holds`, databases `rv2b_<hex>` dropped, straight and through PgBouncer, load 2.3 to 2.5, `results/t6u_prepared.jsonl`): full's hold 0.25 to 0.40 ms at the median, which replaces the "full, prepared" row and the "about 0.3 ms" figure (ADR-0038, "T6 again" and "Alternatives"; point 8 above); the script's name corrected in ADR-0038 and the trial added to the trials' README |
| R-2 | re-check | nit | Fixed: "the wait at 8 callers no longer than a lone caller's" limited to 1 and 5 ms; the 0 ms figures stated (2 processes: lock share 0.737 and 0.725, the wait 1.58 to 1.69 ms against a lone caller's 0.45 to 0.49); the 0 ms 2-process shape added to the install's non-inferiority rule and a lone caller at 5 ms to the existing shapes under its own tolerance (ADR-0038 D1, Acceptance above) |
| R-3 | re-check | nit | Fixed: ADR-0037 says batch 2b is designed and parked behind a trigger in ADR-0038, and names both changes to its section 1 point 4 (the zero raised before `COMMIT`; the refusal carrying the hold, registry-approval and risk-approval ids); ADR-0038 point 9 says "two changes" |
| R-4 | re-check | nit | Fixed: the ceiling's ratio at 1 ms with c of 2 ms is about 1.1, with its formula, (1 + 0.4 + 2) / (1 + 2) = 1.13 (and (5 + 0.4 + 2) / 3 = 2.47 at 5 ms), in ADR-0038 D1, its "What it yields" and "The yield, by shape" |
| R-5 | re-check | nit | Fixed, point 12: the ASCII check on the hashed fields is code in 2b's path, run in the client before the pipeline is sent, a failing record written in stage 1's form; the property test confirms it rather than being the check |
