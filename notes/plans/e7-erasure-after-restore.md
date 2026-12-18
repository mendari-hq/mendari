# E7: an erasure that survives a restore

2026-12-17 · Read at `23cf6552` (origin/main). A design. It changes no source, test, setting or
deployment. The proposal it rests on is
[ADR-0042](../../docs/decisions/ADR-0042-erasures-survive-a-restore.md) (Proposed), a profile of
[ADR-0040](../../docs/decisions/ADR-0040-replay-upgrades-and-recovery.md) section 3, which is
Proposed too. Paths under `core/` are in `src/mendari/`.

`src/mendari/upgrade.py` is not on main at this commit, and another workflow is changing it and
`deploy/site/mendari-site` on another branch now. The steps below that touch either start after
that work merges, and read both files again first.

## Objective

Rows 9 and 11 of the [engineering standard](../../docs/engineering-standard.md) each name the same
gap: "a backup made before an erasure brings the item back and verifies"
([E7 data lifetime](e7-data-lifetime.md), *Files and backups*, the `restore` witness), and "a
stale cut loses what was ... erased" (row 9's drill). After any restore Mendari must:

1. **Detect** that the restored store holds items erased after the backup was taken;
2. **Re-apply** exactly those erasures before the store serves anything, idempotently, with
   `mendari audit verify` (and `--notes`) still passing.

The restores in scope: SQLite's backup API and a raw copy of the files; `pg_dump` and
`pg_restore`; the one-machine site's `restore`, `rollback --restore` and `recover`
(`deploy/site/mendari-site`, `deploy/site/restore.py`, `deploy/site/jobs.sh`); a hosted Postgres
(Neon) put back by its provider.

**Success** is the `restore` witness of `tests/test_data_lifetime_media.py` turning from
`retained` to `covered` on both databases, for every erasure path, with a tampered, missing or
stale record of erasures refused rather than read as "nothing was erased".

## What exists

### The erasure paths and what each chains

| Path | Code | Rows changed | Event, subject, payload keys (pin `mendari-engine-5`) |
|---|---|---|---|
| An input on request (`mendari phi erase`, `POST /api/audit/{id}/erase`, `mendari.client` `erase`) | `core/audit/_retention.py` `erase_input` | `decision_inputs` row deleted; every live note of the decision: `sealed`, `erased_at`, `erased_by` | `note.erased` per note, then `input.erased` on the decision: `{org, reason, erased_by}`, `reason` in `request`, `error` |
| One note (`mendari notes erase`; a held text and an action's arguments are notes) | `erase_note` | that note's body and salt | `note.erased` on its decision: `{org, note_id, reason, erased_by}` |
| Retention (`mendari phi purge`, the scheduled purge) | `purge` → `purge_inputs`, `purge_notes`, `purge_written` | rows older than one cutoff, `PURGE_BATCH` at a time | `input.purged` `{org, retention_days}`; `note.erased` `{org, note_id, reason: retention, retention_days}`; `written.erased` on `written:<round>` `{org, round, erased, reason: retention, retention_days}`; then `retention.purged` on `RETENTION_CHAIN` (counts) |
| A grading round's close | `core/written.py` close | every live `written_items.body` of the round | `written.round_closed` `{org, round, graded, erased, report_sha256, by}` |

Every one is chained in the same write as the rows it changes (ADR-0038). Three facts matter here:

- **Within one store, the chain says exactly what was erased, by id**, except `written.erased`,
  which names a round and a count (ADR-0040 notes it cannot select the items) and
  `written.round_closed`, which needs no ids: it erases every item of the round still live.
- **`audit verify` cannot see a restore.** A restored database is a prefix of the chain, and a
  prefix verifies (`tests/test_restore.py`, `test_retained_restore`).
- **The erasure's own evidence is in the part of the chain the restore removed.**

### Copies outside the database today

| Copy | Holds | Survives which restore | Where |
|---|---|---|---|
| The log's export (statement 6, `docs/spec/log.md` §5.1, §8) | One leaf per chained event: `seq`, `time`, `org`, `subject` (the chain id: a decision id, `written:<round>`), `kind`, both hashes, a nonce. **No payload**, so no `note_id`, reason or retention days | Any restore of the database, once the event was integrated and exported | Site: `backups/log/` (kept as `backups/log-before-<time>` after a restore, ADR-0039 point 12), on the same host. Hosted: nothing until the S3 archive is built (`notes/plans/e5-hosted-archive.md`, not provisioned) |
| The site's kept database | The whole incident database, chain and payloads | The site's own `restore` and `rollback --restore`, until `forget` | `mendari_before_<stamp>` on the same Postgres cluster |
| A Neon restore's earlier state | The database before the restore, where the operator restored to a new branch as the [incident runbook](../../docs/operations/incident-runbook.md) tells, or where Neon keeps the earlier state as a branch (check the plan in use; nothing here relies on it) | A provider restore done that way | Neon, same project |
| Signed daily checkpoints | A head hash and a date | Any | Wherever the operator keeps them |

Today the site's restore ends by printing two `mendari audit export` commands against the kept
database and asks a person to erase again (`continue_restore`, the runbook's step 3). A
`recover` from the continuous archive keeps no incident database. A hand restore keeps whatever
the operator kept.

### What is planned

ADR-0040 section 3 already decides an **independent recovery journal** outside the database and
its host, holding typed intents with opaque tags, written **before** the change it protects. Its
table "Which changes must survive" lists erasures first. The journal's format is a draft on
trial (`notes/plans/e6-recovery-journal-format.md`, `tests/test_recovery_journal_format.py`):
nothing writes one. Its section 11 leaves "a purge by cutoff" open. No keeper, lease or custodian
exists, and the hosted journal's private bucket is not provisioned.

### Marks

ADR-0028: a new table, event kind or payload key raises the writer mark. `/6` is being built now
(`notes/plans/e6-engine-6.md`): its objective says no event kind changes, and its section 1 sends
recovery tables to later marks.

## The core difficulty

A backup made before an erasure cannot carry it. The evidence has to be somewhere the restore does
not roll back, hold no text (ids, tags or digests only), and be trusted enough that its absence
is never read as "nothing was erased". Three questions decide each option:

1. **Where does the record live**, and which restores, mistakes and attackers also take it?
2. **Is it exact**: does it name what to erase, or only that something was?
3. **Is it complete**: can a cut tail of it be told from a quiet period?

## The options

### A. The log's export

After a restore, read the exported leaves past the restored log's size. Each `input.erased`,
`input.purged`, `note.erased`, `written.erased` and `written.round_closed` leaf there is an
erasure the restored chain lacks.

- **Proves:** that an event of that kind was chained on that subject, at that time, in a head the
  log's key signed and the export holds. The suffix is checked to extend the restored log's head
  (a consistency proof, §6.4), so it is that store's own later history and not another log's.
- **Exact?** For an input (the subject is the decision's id) and a round's close (the subject is
  `written:<round>`, and a close erases every item of the round still live): yes. A `note.erased`
  leaf names the decision, never the note. A retention leaf names neither the cutoff nor the
  items. Recovering the payload from the leaf's `event_hash` by trying candidates needs the
  original `erased_by`, which nothing outside holds.
- **Complete?** Only up to the last export. Events in the batch interval before integration, and
  heads committed but not exported, are missing (spec §12). A site with no `MENDARI_LOG_KEY` has
  no log at all.
- **Defeated by:** the host's loss (the site's export is on the same machine); a log reopened on
  the restored database without the old export kept beside (the jobs keep it); the hosted
  deployment, which has no export yet.
- **Costs:** nothing new to write. Reading the suffix walks its entry bundles, about 20 µs a leaf
  (ADR-0039's integrator walk, measured); bounded by the events since the backup.
- **Mark:** none.
- **Without it:** nothing to compare.

**Verdict.** A good **detector** and an independent **cross-check** of another record's
completeness. A source of exact re-application for inputs and rounds only.

### B. An erasure record outside the database

Write, for each erasure, a record of what it erases, to a store the restore does not touch.
Two forms were weighed:

- **B1. A small append-only ledger** of its own (`mendari.erasures/1`, one line each, hash-linked,
  beside the backups or in the site's state folder; a second table in another database for the
  hosted deployment).
- **B2. The erasure lane of ADR-0040's journal**: the same facts as typed `intent` and
  `committed` entries in `mendari.recovery-journal/1`, signed batches, tags in place of ids, a
  seal at each restore.

Both give:

- **Proves:** each erasure that reached its record, with the ids (B1) or tags (B2) it targets,
  its reason (a closed value) and, for retention, its cutoff instant. With the record written
  **before** the database commit (ADR-0040 "A durable intent precedes what it protects"), every
  acknowledged erasure is in it.
- **Exact?** Yes, for every path, including a round close (the round) and retention (the cutoff
  and the kinds it covered).
- **Complete?** Against a cut tail: B2's custodian marks and seal make truncation detectable
  (draft §9, `unsealed`, `fork`, `stale`); B1's hash links show only a change inside it, not a cut
  tail. Both are cross-checked by option A where an export exists.
- **Defeated by:** a custodian on the same host or volume as the database (a raw copy of a folder
  that holds both; the machine's loss); a lost tag key (B2 cannot match); someone with the
  custodian's write credentials (B1 entirely; B2 only by forking, which the custodian's mark
  catches); an older release that opens the restored store and ignores the record (no mark fences
  it, see *Marks* below).
- **Costs:** one durable append before the chain's lock and one after the commit, for each
  erasure, each purge run and each round close; none per decision. A site's custodian on a
  mounted folder of another host is a few ms an append (an estimate, to be measured); an S3
  conditional write with Object Lock some tens of ms (an estimate). A batch with an Ed25519 and
  an ML-DSA-65 signature is about 3.5 KiB, so 100 erasures a day is about 130 MB a year with
  every batch kept (an estimate from the draft's sizes). An outage of the custodian blocks
  erasures (ADR-0040: never acknowledge an erase on a local latch alone).
- **Mark:** none for the record, which is outside the database. See *Marks* for the events the
  re-application chains.
- **Without it** (not enrolled, or unreachable): the owner's choice, below.

B1 is smaller to build, but a second format with weaker guarantees than one already drafted,
reviewed and vector-tested, which would have to be migrated into the journal later. **B2 is
preferred**, built as the journal's first producer and its first reader, ahead of the keeper.

### C. The operator re-supplies it

Today's path: the site's restore prints `mendari audit export --since <backup>` against the kept
database, and the runbook's step 3 lists the commands to erase again.

- **Proves:** whatever the kept database holds, which is everything, exactly, with payloads.
- **Defeated by:** the kept database's absence (`forget` run, the cluster lost, `recover` from the
  archive, a hand restore with no copy kept, a provider restore in place); a person who skips a
  line or types the wrong id; a person who never reads the message. Nothing checks that it was
  done: the restored store serves meanwhile.
- **Costs:** nothing to build; an operator's time at every restore.
- **Mark:** none (`phi erase` and `notes erase` chain the existing kinds).

**C', automated.** The same source, read by a command instead of a person: `mendari recovery
erasures --from <the kept database>` checks that the restored chain's head is an event of the
kept chain (so the restored store is a prefix of it), reads the erasure events after it, and
re-applies them (below). This is exact and needs no new store, and it closes the site's
`restore` and `rollback --restore` now, since both keep the incident database. It does nothing
where no incident database survives.

### D. The hosted Postgres, restored by its provider

The engine does not see a Neon restore happen: the deployment's `DATABASE_URL` is pointed at
another branch, or a branch is reset, and the next request meets the older rows.

- **What exists:** nothing outside the database holds a head or an erasure (spec §12: "until its
  store is built ... nothing outside the database holds a head").
- **C' fits** where the operator restored to a **new branch**, as the runbook says: the old branch
  is the incident database. Run the command against it before pointing the deployment at the
  new one.
- **A fits** once the S3 archive (E5 phase 6) exists: the newest exported head ahead of the
  database's own log is a restore, found on the first integrator turn (ADR-0039 point 4,
  `exported`).
- **B2 fits** once a private journal bucket exists (ADR-0040: a separate private locked
  repository, never the public archive). The check runs on each instance's first request and on
  the scheduled jobs.
- **An interim custodian** (a store of the same hosting account other than Neon) survives a Neon
  restore and an operator's mistake, not an insider. Owner's choice, below.
- **Cost:** a read of the journal's mark (one object) on each cold start, and one indexed lookup;
  estimated tens of ms, to be measured against the cold-start budget.

### Compared

| | A. Log export | B2. Journal, erasure lane | C. Operator | C'. Kept database, automated | D. Hosted |
|---|---|---|---|---|---|
| Survives the machine's loss | If exported off it (not today on a site) | Yes, with a custodian on another host | Only if the copy is off it | No | Through A or B2 |
| Exact for inputs / notes / rounds / retention | Yes / no / yes / no | Yes / yes / yes / yes | Yes, if done | Yes / yes / yes / yes (a `written.erased` by its time, see below) | As its source |
| A cut tail found | Up to the export | Yes (seal, custodian's mark) | No | Not needed: the whole database | As its source |
| Holds text | No | No (tags, closed values) | The export holds ids and payload keys, never text | No | No |
| New store to run | No | Yes | No | No | Yes |
| Mark | None | None | None | None | None |
| Serves before re-applying | Refused once detected | Refused (owner's choice) | Serves | Not with the restore step | Refused (owner's choice) |

## The recommendation

**Three layers, each closing what the one before cannot, and none raising the mark.**

1. **C' first, in the site's restore** (no new store). A new restore step `erasures`, between
   `configure` and `hold`, runs `mendari recovery erasures --apply --from <kept database>` on the
   restored database. The step is observed like the others (`deploy/site/restore.py` `STEPS`,
   `next_step`): it is done when the command's `--check` finds nothing left. The same command,
   by hand, serves a hand restore or a Neon restore to a new branch, where the incident database
   still exists.
2. **A as the detector** everywhere a log export exists: an engine whose database's log is behind
   the export of the same origin, or a restored database whose export was kept beside under
   another name, is a restored store. Detection refuses to serve (owner's choice below); the
   export's erasure leaves past the restored size are listed by kind and subject, and every one
   must be accounted for by layer 1 or 3, or the store stays refused.
3. **B2, the journal's erasure lane, for everything else**: `recover` from the archive, a lost
   machine, a hand restore with no copy kept, a provider restore in place. It is the only layer
   that survives the database, its host and its backups together, so it is what closes row 9's
   "independent recovery records" for erasures.

### Detecting a restore

A store is **behind its erasures** when any of these holds:

- the journal's newest `committed` erasure names an event (`witness: event:<hash>`) whose
  `(prev_hash, hash)` pair is not in `audit_events` (the unique predecessor index answers it);
- an `intent` in the journal has no `committed` and one of its targets is live in the store (a
  crash between prepare and confirm; the bounded confirmer of ADR-0040 step 4 keeps this rare);
- the log's export of this origin is larger than the database's log;
- the database's log origin differs from the export's and the export's leaves past the restored
  bridge include an erasure kind (the site's restore case, ADR-0039 point 12).

Since a restored chain is a prefix of the original, if the newest witnessed erasure is in it, so
is every earlier one: the steady-state check is one read of the custodian's mark and one indexed
lookup. Only a store found behind pays for the full comparison.

Where it runs: `mendari serve` before readiness turns `ok`, each hosted instance's first request,
the jobs' first turn, `mendari migrate`, and every site step that starts the engine
(`start`, `upgrade`, `restore`, `rollback`, `recover`). A store found behind answers readiness
`503` with the database check `erasures_pending` (a sibling of `not_migrated` and `fenced` in
`server/system.py`), and the System view says what to run.

### Re-applying

**Rule: erase every target the record names that is live in the restored store.** That is exact,
because:

- an erasure the backup already held has no live target left in it;
- an erasure made after the backup finds its targets live, if they existed when the backup was
  taken, and nothing to do if they did not (created after the backup, they are not in it);
- none of the erased things is ever written again under the same id: a decision's input is
  written once, a note's body once, a grading item's body once.

So the step is **idempotent by state**: a second run finds no live target, chains nothing and
changes nothing. No marker of "already re-applied" is needed in the database.

What each record re-applies, with **existing** event kinds, keys and values:

| Record | Re-applied as | Chained |
|---|---|---|
| Input on request or for an error | `erase_input`'s writes, restricted to the targets: the input row and the notes named | `note.erased` per note and `input.erased`, `reason` from the record, `erased_by` `mendari:restore` |
| One note | `erase_note`'s write | `note.erased`, `reason` from the record, `erased_by` `mendari:restore` |
| Retention run | `purge_inputs`, `purge_notes`, `purge_written` with the recorded cutoff instant and retention days (a new `cutoff` argument where they take `_at` today) | `input.purged`, `note.erased` (retention), `written.erased`, as a purge chains them; no `retention.purged` summary, whose `source` is `schedule` or `command` |
| Round closed | the round's close, run again in the restored store, `by` `mendari:restore` | `written.round_closed`: the report over the grades this history holds, and its hash |

- `mendari:restore` matches `SYSTEM_ID` and is reserved: `phi erase`, `notes erase` and the erase
  route refuse it as a person's identity, so an auditor can tell a re-application from a request.
- A re-closed round's report differs from the lost one when grades were given after the backup:
  it reports what this history holds. The original report's hash is in the log's export, if any.
- From C' (the kept database): `written.erased` names a round and a count. Its items are those
  of the round with `created_at` before the event's time less its retention days. The purge
  computed its cutoff from an instant a few ms before the event, so an item created in those ms
  would be erased once more than it was. The journal records the exact cutoff and has no such
  window.
- Re-application runs in the same exclusive sessions as the erasures themselves (ADR-0038), one
  record at a time, before the store serves; then a SQLite store's log is truncated waiting
  (`truncate_wal(wait=True)`), as the purge does.
- The site's `checkpoint` step comes after it, so the restore's checkpoint covers the
  re-applied events; the `reopen` step comes before it, so their leaves go to the new log.

### Writing the journal's erasure lane

For every path in the table of *What exists*:

1. **Prepare**, after validation and before the chain's lock: append an `intent`, `restriction:
   erase`, with its targets as tags (draft §8, `mendari.recovery-subject/1`: kinds `input`,
   `note`, `round`) or, for retention, a cutoff and the kinds it covers; and its closed `reason`.
   Wait for the custodian's durable position. A failure refuses the erasure (`503`, nothing
   erased; owner's choice below).
2. **Commit** as today, unchanged.
3. **Confirm**, outside the lock: append `committed` with `event:<hash>`, the last event the
   erasure chained. A lost confirmation is finished by a bounded worker, which finds the event
   by the intent's targets (an `input.erased` on a decision whose tag matches, after the intent's
   position).
4. **At a restore**, the restore run seals the generation (draft §5, `seal`), re-applies, and
   opens the next generation, whose first entries carry every erasure intent of the sealed one
   forward (draft §11, "the next generation"). A second restore therefore cannot forget them.

Draft changes this needs (the journal's format is a draft, so none is a compatibility break):

- the intent's payload gains `reason` (`request`, `error`, `retention`: a closed value, not free
  text);
- a retention intent: `cutoff` (the instant, in the chain's time form) and `kinds`, in place of
  `targets`, which closes the draft's open item "a purge by cutoff";
- the subject kinds `input`, `note` and `round` are listed in §8;
- a vector for each, valid and refused (`scripts/journal_vectors.py`).

The tag key is the deployment's (draft §8), kept outside the database and its backups
(`MENDARI_RECOVERY_TAG_KEY`); the journal's signing key likewise. Matching a record costs one
HMAC per live candidate row (inputs kept, notes with a body, grading items with a body), paid only
by a store found behind.

### When the record is missing

| Situation | Behaviour proposed | Alternative |
|---|---|---|
| Not enrolled (no journal configured) | Layers 1 and 2 only. Readiness `ok`; the System view says erasures do not survive a restore that keeps no incident database. Today's behaviour, said out loud | Refuse to start once a release has the journal, until enrolled or explicitly declined |
| Enrolled, custodian unreachable at start | Readiness `503`, `erasures_unknown`: nothing served | Serve with automation held and an alert |
| Enrolled, journal refused by the verifier (signature, `fork`, `stale`, `unsealed`, another deployment) | `503`, `erasures_unknown` | none: a tampered record is never read |
| Journal accepted, log export shows erasure leaves the journal does not account for | `503`, `erasures_incomplete` | Re-apply what the journal has and serve with an alert |
| Restored database from before enrolment | Detected (its chain lacks the newest witness); re-applied; the gap between the backup and enrolment is reported and covered only by layers 1 and 2 | Refuse such a backup |
| Tag key lost | `503`: targets cannot be matched | Erase every candidate of the subjects the export names (over-erasure) |

## Marks

**None of this raises the engine's mark, and none of it rides `/6`.**

- The journal is outside the database: no table.
- Re-application chains `input.erased`, `note.erased`, `input.purged`, `written.erased` and
  `written.round_closed` with keys they already have and values their stored contracts already
  allow (`tests/contracts/stored/engine/*.schema.json`: `input.erased` `reason` in `error`,
  `request`; `erased_by` text; `written.erased` `reason` `retention`). Reserving `mendari:restore`
  is a validation change.
- Detection reads; readiness states are not stored.

So the build can land before, with or after `/6`, and should not wait for it. Two things would
need the mark after `/6`, and this plan does not propose them:

- an event that names the erasure it re-applies (a `restores` key, or a kind of its own), which
  an auditor might prefer to `erased_by: mendari:restore`;
- ADR-0040's `recovery_ops` witness row and the generation recorded in each store, which is what
  would let the database itself refuse an older release that ignores the journal. Until then,
  **an older release opening a restored store serves what was erased**: only the operator's
  choice of image prevents it. Both belong to the mark that carries ADR-0040's recovery tables.

## Statement 6 and statement 9

- The log's export already holds, outside the database, each erasure's kind, subject and time.
  The journal adds tags and closed values, never an id in clear (draft §8), so it reveals nothing
  the export does not, to anyone without the tag key.
- Statement 9 wants independent recovery records and an archive off the machine. The journal's
  custodian on a second host is the first independent recovery record that exists; its rows in
  row 9 change from "No keeper or journal exists" to the erasure lane only, with the keeper,
  holds, revocations and effects still open.

## Tests to write first

All on SQLite and Postgres, synthetic data only (the fixture agents' cases), in a new
`tests/test_erasure_restore.py` unless named. Each restore is made the four ways the current
witness makes it: SQLite's backup API, a raw copy of the files, `pg_dump`/`pg_restore`, and for
the site, the Docker rehearsal.

| # | Case | Expected |
|---|---|---|
| 1 | Backup; erase an input on request; restore | Detected (`erasures_pending`); `audit verify` passes before re-applying (as today) |
| 2 | Then re-apply | The input and its notes are gone (`inspect_store` finds neither canary); one `input.erased` and its `note.erased` chained with `erased_by: mendari:restore` and the original `reason`; `verify(notes=True)` passes, `erased` counted |
| 3 | Re-apply again | No event chained, the chain's head unchanged, no row changed |
| 4 | The same for one note, a held text, an action's arguments, a round's close, and a retention run | Each erased; a retention item created **one tick after** the recorded cutoff survives; a closed round's report hashes the grades the restored store holds |
| 5 | Backup taken **after** the erasure | Nothing detected; nothing chained |
| 6 | Erasure intent prepared, the commit never made (process killed in between) | Re-applied on restore (the restrictive reading), and counted as such |
| 7 | Confirmation lost after the commit | The worker confirms; detection still exact |
| 8 | Journal batch altered; tail cut; other deployment's journal; stale custodian mark | Refused (`erasures_unknown`), the restored store not served; never read as empty |
| 9 | Journal tail cut, with the log's export ahead and holding the cut erasure's leaf | `erasures_incomplete` |
| 10 | Journal unreachable at erase time | The erasure refused (`503`), nothing erased, nothing chained |
| 11 | No journal; the site's restore with its kept database (layer 1) | The step `erasures` re-applies from `mendari_before_*`; `restore --resume` cut at that step resumes and changes nothing more (`tests/test_site_recovery.py`, offline; `tests/test_upgrade_rehearsal.py` with Docker) |
| 12 | The kept database is not the restored one's later history (another database) | Refused: the restored head is no event of it |
| 13 | A person's `--by mendari:restore` | Refused by `phi erase`, `notes erase` and the route |
| 14 | Canaries in input, note, held text, arguments, grading body | None in the journal's bytes, a log line, a span or a metric of the re-application (`tests/test_telemetry_canary.py` style) |
| 15 | Lock | No journal I/O under the chain's lock; round trips under the lock unchanged (`tests/test_round_trips.py`, the lock ratchet) |
| 16 | A provider-style restore on Postgres: the suffix's rows removed by a point-in-time copy (a `pg_dump` taken earlier, restored over a new database the engine is pointed at) | Detected on the first request; served only after re-applying |

Existing tests that change: `tests/test_data_lifetime_media.py::test_retained_restore` (the
observation becomes `covered`, with the re-application in place of the operator's erasure),
`tests/test_recovery_inventory.py` (the erasure kinds classified as journaled),
`tests/test_recovery_journal_format.py` and the vectors (the draft's additions),
`tests/test_restore.py::test_the_runbook_shows_the_commands_the_restore_test_runs`.

## Build steps and the files each touches

0. **This page and ADR-0042.** `notes/plans/e7-erasure-after-restore.md`,
   `docs/decisions/ADR-0042-erasures-survive-a-restore.md`; the ADR's line in `mkdocs.yml` comes
   with step 1.
1. **Re-application from a kept database (layer 1), no new store.** `core/recovery/erasures.py`
   (new: read a source's erasures after a head, re-apply by the rule above),
   `core/audit/_retention.py` (a `cutoff` for the purges; restricted erasure of named targets;
   the reserved identity), `core/written.py` (close by `mendari:restore`), `cli.py` (`mendari
   recovery erasures --check | --apply --from`), `server/audit_routes.py` (the reserved identity),
   tests 1 to 5, 11 to 13 from a kept database. Docs: `docs/operations/incident-runbook.md`
   (step 3 for erasures becomes the command), `docs/deploying-with-phi.md`.
2. **The site's step** (after the other workflow merges): `deploy/site/restore.py` (`STEPS` gains
   `erasures` after `configure`; `next_step` asks the command's `--check`),
   `deploy/site/mendari-site` (`continue_restore` runs it; the last message no longer asks a
   person to erase again), `src/mendari/upgrade.py` if the rollback path goes through it,
   `tests/test_site_recovery.py`, `tests/test_upgrade_rehearsal.py`,
   `docs/guides/install-at-your-site.md`.
3. **Detection (layers 2 and 3's check)**: `core/recovery/erasures.py` (behind or not),
   `server/health_routes.py` and `server/system.py` (the states `erasures_pending`,
   `erasures_unknown`, `erasures_incomplete`), the server's startup, `core/log/` (the export's
   size and origin against the database's), tests 1, 5, 9, 16.
4. **The journal's erasure lane**: the draft's additions first
   (`notes/plans/e6-recovery-journal-format.md`, `scripts/journal_vectors.py`,
   `tests/vectors/recovery-journal/`, `tests/support/recovery_journal_format.py`), then, once
   ADR-0040 and ADR-0042 are accepted, the format moves to `src/` (`core/recovery/journal.py`,
   `core/recovery/custodian.py` with a folder adapter and an S3 adapter, `core/recovery/tags.py`),
   the settings (`settings.py`, `install.py`'s check, `docs/deploying-with-phi.md`'s table), the
   prepare and confirm around each erasure path, the confirmer, tests 6 to 10, 14, 15.
5. **Hosted**: the S3 custodian in the private bucket, the first-request check, test 16 against
   a disposable bucket prefix. Waits for the owner's provisioning.
6. **Evidence**: `notes/plans/e7-data-lifetime.md` (the `restore` row and "Claims left open"),
   `docs/engineering-standard.md` rows 9 and 11.

## Decisions that are the owner's

1. **A restore whose erasures cannot be established**: refuse to serve (proposed), or serve with
   automation held and an alert.
2. **An erasure while the journal's custodian is unreachable**: refuse it (proposed, ADR-0040), or
   erase, keep a local record, alert, and send it when the custodian returns, accepting that a
   restore in between brings the item back.
3. **The site's custodian**: a second host only (ADR-0040), or also a folder on the same host as a
   reported, weaker profile that covers a restore but not the machine's loss.
4. **The hosted journal**: provisioning a private locked bucket in a separate account (spending,
   credentials), or an interim custodian of the same hosting account, which survives a Neon
   restore and an operator's mistake but not an insider.
5. **An intent with no confirmation**: re-applied (proposed, ADR-0040's restrictive reading), which
   may erase on a restored copy something whose erasure was answered with an error.
6. **Before enrolment, a note erasure the log's export alone shows**: list it for a person
   (proposed), or erase every live note of that decision older than the leaf (over-erasure).
7. **Automatic re-application** inside `restore`, `rollback --restore` and `recover`, and on the
   hosted deployment's detection (proposed, statement 9: no step by hand), or a command a person
   runs while the store is refused.
8. **How a re-application is named**: `erased_by: mendari:restore` with no mark (proposed), or a
   key naming the original erasure, on the mark after `/6`.
9. **Enrolling production**, which writes to production's settings and starts a new dependency.

## What stays open

- **The backups themselves.** Re-application acts on a restored store. A dump, a base backup of
  the continuous archive, Neon's history and an export at rest still hold the erased bytes until
  they expire. Row 9's "bound how long an erased input stays in the archive" is not touched here.
- **A restore read outside Mendari** (`pg_restore` then `psql`, a SQLite file opened by another
  tool): nothing can apply an erasure to a copy Mendari never opens.
- **An older release** opening a restored store ignores the journal until a mark fences it.
- **A keyed erase retried after a restore**: its idempotency key may be gone with the suffix; the
  retry then answers "nothing to erase" instead of replaying the first answer (ADR-0040, "Keyed
  request ... Preserve spent operation identities").
- **Everything else a restore undoes**: revoked keys and clients, removed memberships, holds,
  denied releases, spent operations. The journal's lane is built for erasures first; the same
  rule (a restriction prepared before, re-applied after) is ADR-0040's for the rest, and the site's
  last message still asks a person to repeat those.
- **Measurements**: the custodian's append latency, the cold-start cost on the hosted deployment,
  and the journal's growth are estimates above until measured.
- **The registry**: no erasure path there today; nothing here covers `hub_events`.
