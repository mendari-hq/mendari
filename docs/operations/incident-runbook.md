# Incident runbook

What to do when something goes wrong with a Mendari deployment. This page covers how bad it is,
who is told, the first moves (hold automation, revoke access), telling the people affected, and
getting the database back from a backup with its audit chain checked.

Each step names the command or page that does it. The commands write to the server's database
directly (`--db`, or `$DATABASE_URL`), so they work with the server down.

Keep a copy of this page where the people on call can read it when Mendari cannot be reached.

## How bad is it

| Severity | When | First response |
|---|---|---|
| **SEV1** | Possible harm to a patient, or a breach. Any of: an emergency message automated or routed away from a nurse; one organization's data shown to another; a key, client or session misused to read cases; the audit chain fails verification (`mendari audit verify`, or an `audit_broken` alert); every decision failing for 15 minutes or more. | At once, day or night: hold automation for what is affected (everything, if unsure), revoke what was misused, page the owner. |
| **SEV2** | Safety margin lost, no known harm. Any of: a monitor alert `automated_wrong` or `accuracy`; `provider_errors`; readiness failing (`503` from `/api/health/ready`) for less than 15 minutes; a leaked key that may only decide; alerts that could not be posted: `mendari monitor` exit 3, a scheduled monitor answering `not_delivered` or `retried.failed` above 0, or deliveries left `pending` or `failed` (`failed` after one try usually means the webhook's address or token is wrong). | Within the working day: hold the agent if its decisions are automated, then find the cause. |
| **SEV3** | Service worse, not less safe. Any of: `drift`, `overrides`, `latency` or `abstention` alerts; a quota reached (`quota_reached`); a day that ended with organizations not monitored (`monitor_incomplete`, sent once, by the next day's first run). | Next working day. |

Automation only ever falls back to people. A hold, a quota, a failed provider or a passed
deadline sends decisions to the review queue: a degraded Mendari is slower, never more automatic.
Treat anything that looks like the opposite as SEV1.

## Who is paged

- **The owner**, the deployment's operator, through the status provider's paging and the alert
  webhook (`MENDARI_ALERT_WEBHOOK`). Until there is a rota the owner is on call. Who else is
  paged, and how, is the owner's to set ([status checks](status-checks.md), gate `status-page`).
- **An organization's administrators**, for what is theirs: they see their organization's
  administrative events (keys, clients, holds, members) in the Access view and at
  `/api/audit/administrative`.
- Alerts carry ids and counts, never case text, so a page never holds a patient's data.

## First moves

1. **Hold automation** for what is affected, so every decision goes to a person while you find
   out ([Holding automation](automation-hold.md)). From the command line, for every
   organization:

   ```bash
   mendari automation hold --all-orgs --reason "incident 7" --db "$DATABASE_URL"
   ```

2. **Revoke access** that was misused or may have been: a key, a client, every credential of an
   organization, everyone's sessions ([Revoking access](revoking-access.md)):

   ```bash
   mendari access revoke key <id> --reason "incident 7" --db "$DATABASE_URL"
   mendari access end-sessions --kind all --reason "incident 7" --db "$DATABASE_URL"
   ```

   `--kind all` signs out every person and every EHR launch; `--kind people` leaves the
   launches signed in, and `--kind launches` the people.

3. **Keep the evidence** before changing anything else:
   - the chain's state (`mendari audit verify --db "$DATABASE_URL"`, and note its `head`);
   - what the incident touched (`mendari audit export --db "$DATABASE_URL" --out ...`, or
     `--administrative` for keys, clients and holds);
   - the security log lines for the window (stdout, JSON lines).

## Overloaded: 503s with a time to retry

Every wait is bounded ([ADR-0029](../decisions/ADR-0029-every-wait-is-bounded.md)): an
overloaded deployment answers `503` with a `Retry-After` where it used to be slow, and says why
in the security log. Count the lines by event and `reason` for the window:

- `store.busy`: a wait on the database ran out. `lock`: a transaction waited for a lock another
  held (the chain's, or a counter's row) past `MENDARI_DB_LOCK_WAIT_S`; `statement` or `idle`: a
  statement ran, or a transaction sat, past its bound; `connection`: no connection of the
  process's pools was free in time (a counter's, `MENDARI_DB_COUNTERS`, is waited for the lock's
  bound at most); `row`: a write's session found a row it locks held by another transaction, and
  was refused at once rather than wait for it (tried again). A burst of `lock` with no load says a holder stalled: the database ends it
  after `MENDARI_DB_IDLE_S`, and the waits end with it. Counters stalled so hold only the
  counters' connections: reads, readiness, signing in, a token and holds still answer, while
  decisions, evaluations and other requests counted against a rate limit or a quota may be
  `connection` until the holder is ended.
- `decide.shed`: work that calls a model was refused for want of a slot (`slots`), or because
  its organization held its share (`org_share`). Many in one organization: its agent's own
  service is slow or down, and holds its slots for a deadline each.
- `audit.order`: the daily checkpoint's verification found a decision automated, or an action
  released on its own word, past a hold, a registry approval's revocation or a risk approval no
  longer in force (ADR-0037). `legacy` (written before `mendari-engine/4`): a race an older
  release could make, information only. `error`: alerted as `audit_order`; this release holds
  every write to its stops under the chain's lock, so treat it as an incident: run
  `mendari audit verify` and read its `order` findings (ids only).
- `log.order`, `log.untrusted`, `log.clock`, `log.lagging` (each also a critical alert,
  `log_order` and so on, once an episode; ADR-0039): the engine's log is not being signed.
  `order`: an event did not become visible in the chain's order after a few reads (a database
  under strain; it is tried again each batch). `untrusted`: the log or the chain in the database
  is not what the integrator walked (a row altered, the log rolled back or replaced since this
  process started), or its name is not the one `MENDARI_LOG_ORIGIN` holds: nothing is signed
  over it. Run `mendari audit verify`; check that `MENDARI_LOG_ORIGIN` is the name you set (the
  one `mendari log reopen` printed, the installer wrote, or you set before the upgrade that
  opened the log), never one read from the database since, which whoever wrote the database
  could have chosen; then restart the engines. A key with no name set stops the server at start
  instead (the message names the setting). The first time, set the name before the upgrade
  that opens the log: its migration names the log from `MENDARI_LOG_ORIGIN`
  ([Upgrades](upgrades.md)). A deployment whose log was opened before it set one reads the
  name once from the database it trusts (`SELECT value FROM settings WHERE name =
  'log.origin'`), checks it against a receipt or head it holds, records it, and sets it. `clock`: this server's clock is more than five
  minutes behind an event's or the last head's time; fix the clock. `lagging`: the oldest event no
  signed head covers is older than `MENDARI_LOG_LAG_ALERT_S`; one of the three above, or an
  integrator that stopped (the server's log names the error's type).
- `log.export` (a critical alert, `log_export`, once an episode; a one-machine install's jobs
  say `THE LOG'S EXPORT WAS REFUSED` and their container turns unhealthy): the engine's newest
  head does not extend the last one in `backups/log/` (`fork`: another history at a size the
  export holds; `rolled_back`: the database is behind the export; `tiles`: a row or a file does
  not hold; `origin`: the database's log is not the one `MENDARI_LOG_ORIGIN` names: a reopen's
  new name not yet set on every instance (`mendari log reopen` changes the database and only
  prints the name to set; `mendari-site restore` records it in `.env` in a step of its own, which
  can fail: compare `SELECT value FROM settings WHERE name = 'log.origin'` with the name the
  reopen printed, and set it), or else a change of the database alone), and nothing was
  written. Treat it as the audit trail not verifying: hold automation, keep the database and
  `backups/log/` as they are (copy both off the machine), run `mendari audit verify` and
  `mendari log verify --dir backups/log --entry <the trust entry>`, and compare the newest head of
  each ([The log's export](log-export.md)). A database put back from a backup on purpose is a
  restore: open a new log (below), and the jobs keep the old export beside the new one, and say
  so (`holds the export of another log`, on their error output).
- **The log's export, a torn line** (the jobs say `heads.jsonl ends in a torn line`, and their
  container turns unhealthy; nothing is alerted, nothing was sent): a crash, a power cut or a full
  disk stopped a head's line in the middle of its append. This is the machine, not the database.
  Free the disk if it is full; copy `backups/log/` aside (`cp -a backups/log
  backups/log-torn-$(date -u +%Y%m%dT%H%M%SZ)`); check that the file's last byte is not a newline
  (`tail -c 1 backups/log/heads.jsonl | od -c`) and that every line before it is whole; then cut
  the torn tail: `sed -i '$ d' backups/log/heads.jsonl` (it removes the last line, the torn one).
  The next minute's export sends the line before it, and appends the newest head again.
- **The log's export, cut short** (the jobs say `... in backups/log is cut short`; `mendari log
  export --dir` says `refused: tiles (... is cut short ...)`): a file the export renamed in was
  lost before it reached the disk (a power cut), and holds less than the start of what the
  export sends now. Copy `backups/log/` aside as above, check that the file holds the start of
  what it should (it is empty, or shorter), and delete it: the next export writes it again
  whole. A file that holds other bytes than the export's start is `would change`, not this: treat
  it as a refused export (above). `mendari log verify --dir` afterwards names any file an
  earlier export wrote that is still short (`tiles`): take it from the copy off the machine.
- `log.failed` (a critical alert, `log_failed`): the hosted log's scheduled integration raised
  (its error's type is named, nothing else). It is tried again at its next run; the System view's
  `log` job shows the failure. Read the function's log for the error and fix what it names.
- `decide.unrecorded`: a decision was made and could not be recorded, so it had no effect, after
  its record was tried again until its deadline. This is to be 0; any is the database failing to
  keep up, and its `ids` are the decisions to tell their callers about (their model calls are in
  the usage ledger).
- `eval.unrecorded`: an evaluation, or a job's slice, ran and was not kept (or a draft's tests
  in the agent store, which are refused the same way). Its `reason` says why: a wait (`lock`,
  `statement`, `idle`, `connection`, `row`) is a busy store, which stopped one of
  its remote calls (its budget could not be counted, its agent's connection could not be read)
  or kept its report from being saved before its deadline: run it again once the database
  answers, and like `decide.unrecorded` it is to be 0. `evaluation_deadline` means a keyed
  synchronous run reached its four-minute work limit. For an evaluation request,
  ask for fewer cases with `limit`. A version's tests run the whole selection.
  For `evaluation_changed`, reconcile calls made before the provider configuration changed.
  If `paid_again` is true, review costs before restarting. No partial report was saved.
  `stop` is an instance told to stop while
  it ran: it is run again elsewhere. `budget_exhausted` and `quota_exhausted` are a daily count
  that ran out part-way (the deployment's budget, an organization's `eval_llm` quota): raise it,
  or run it again tomorrow. `connections` is every connection to the services the instance
  calls, or every lookup of their names, in use, and `resources` its host refusing what a
  connection needs at every address of the service (open files, buffers, memory, a thread): both
  are to be 0, and a run of them says the host's limits are too low for the work at once
  (`ulimit -n` above all). `outbound` is the deployment's own egress proxy out of reach, or
  outbound settings that make no client (`HTTPS_PROXY`, `SSL_CERT_FILE`): fix them. A proxy that
  turns a call away (`403`, `407`) answers for where the call was going, which the service's DNS
  chooses: that is the agent's, in the report, and a report whose every call failed so says the
  proxy turned them all away. `credential_unavailable`, `insufficient_credit` and `rate_limited`
  are the deployment's own account at an `llm` variant's model provider refusing its key, its
  credit or its rate (or a key it lacks, or cannot send): set the key or add credit. An
  evaluation waits a rate limit out, so `rate_limited` is one it could not wait for: a limit
  counted by the hour or the day, something else using the account at once, or, on the
  evaluation route, more than about two minutes of waiting in all (run it as a job, or with
  fewer cases). For a job's slice it is a case dropped part-way (`JobCaseUnfinished`): one
  case makes more calls than the account answers in the time a slice may wait, or, with a long
  decision deadline, the slice's own time had no room for the wait (its words say which).
  `time` is a job's slice whose own time ran out while a case waited for the database part-way
  through it (`JobCaseUnfinished`): not a busy store, whose own bound had not run out, but a
  store slower than what the case had left, at a long decision deadline or after the slice
  waited for its model account part-way through that case; a run of them says the database
  answers slowly, the model account's rate limit is holding cases back, or the deadline leaves
  slices too little time.
  `unreadable` is an organization's saved token for the agent's connection that the deployment's
  keys cannot open: its administrator sets it again, or the key it was sealed with is restored.
  A refusal of the agent's own service is never one of these: it is the agent's, and kept.
  Nothing of an evaluation's run was saved either way, and its model calls are in the usage
  ledger. A job's slice keeps every case it decided whole before the case it was deciding, drops
  that one, its calls in the usage ledger too, and is advanced again from them; where that case
  had calls paid for, its answer carried no `Retry-After` and `"paid_again": true`, and the job
  refuses every advance without `{"pay_again": true}` until a person advances it, paying for
  those calls again.
- `eval.waiting`: an evaluation job's slice ended at the model account's rate limit, at a
  case's first call, with nothing paid for that case, and the job goes on once the provider's
  time has passed (`count`: those seconds). The slice's answer says that time: beside the job's
  progress where it kept cases, as `JobWaiting` where it kept none. Not a fault: the job is
  going at the account's pace, and it keeps what it decided. Many of them while live decisions
  go to people with `rate_limited` say the evaluation and the live traffic share one account's
  limit: give evaluations a key of their own.
- `store.partial`: a request met a busy store after it had changed something (a CDS order hook
  that recorded some of its orders, a write whose answer could not be read back), and was
  answered so: a `503` with no `Retry-After` (`PartlyDone`), or, for an order hook, the cards of
  the orders it decided and one naming the rest. Check the adjacent `store.busy` or
  `decide.unrecorded` line. A [keyed CDS hook](../guides/api.md#retrying-a-cds-hook)
  can resume the remaining orders. First check the key lifetime, rotation and restore
  history as below. Keep the same key, caller, FHIR base and request, and sign each
  attempt afresh. For a call protected by its hook instance alone, keep the original
  instance and context. Reconcile an unprotected call before sending anything again.
- `stop.cut`: an instance told to stop still had requests running six seconds after its drain
  (`MENDARI_DRAIN_S`), and cancelled them: their callers got no answer of Mendari's, and a
  decision among them may or may not have been recorded (its id is in the audit trail if it
  was). This is to be 0; any says the drain is shorter than the work it held, or the database
  was too slow to take the last records.

A hold is tried for a minute before it is refused, so holding automation (First moves, 1) works
through an overload that refuses other writes. Liveness (`/api/health/live`) stays up throughout:
a probe does not restart an overloaded engine.

## A version's test run lost its response

1. For a [keyed run](../guides/api.md#retrying-a-versions-tests) within 24 hours,
   retry the same request as the same author in the same organization. Keep the
   original key. A completed retry shows the counts without rerunning cases.
   Clicking **Run the tests** again creates a new key.
2. Follow `Retry-After` for an active reservation. Stop on `paid_again`, a
   conflict without a retry time or an unverifiable receipt. Check usage and
   provider records before approving another attempt. An `input.read` event
   records an attempted case and cannot establish that the run completed.
3. If a source was erased or purged, rebuild from eligible reviews. Use a new
   key for a new selection. Earlier counts do not authorize using the old data.

## A FHIR decision or Task lost its response

1. For a [keyed FHIR decision](../guides/api.md#retrying-a-fhir-decision) less than a
   day old, retry the same request under the same principal and organization with its
   original key. First check that no input hash key rotation or restore crossed the
   request. If one did, check the audit trail before sending anything. Keep keys, salts
   and case data out of incident reports.
   For [SMART](../guides/api.md#retrying-a-smart-decision), keep the same active launch,
   window pin, agent and focus. Stop if the launch ended, changed or lost permission.
   A refusal can follow a commit if the session ended while the answer was being built.
   Have an authorized reader check the organization's trail before anyone decides again.
   Never copy launch credentials into an incident report.
2. Respect `Retry-After` on a live reservation. Stop on a `409` without a retry time,
   a `410`, a changed request (`422`) or a server that refuses keys. Check the committed
   decision by its identifier. A JSON replay can omit the Task. The FHIR operation
   returns a terminal OperationOutcome when it cannot reconstruct a safe proposal.
   A later review may have changed the served Task.
3. If a Task write to the EHR lost its answer, search that EHR by the decision
   identifier before another write. Keep the Communication claimed until the result
   is known. Reconcile an existing Task with the workflow owner. Use a conditional
   create only when the EHR supports it and the work is still authorized.

## Telling people

- **The organizations affected**: tell their administrators, whom the organization ids in the
  alerts and the administrative events identify. Say what happened, when, what was held or
  revoked, and what they must do (make a new key, sign in again). Never put case data in a notice.
- **Everyone using the deployment**: post an outage on the status page (the owner's provider).
  Use the same words, and leave out anything about any one organization.
- **What the law asks**: a deployment that holds patient data follows its own agreements, and
  the law that applies to it, on telling people. This runbook does not replace them. The
  project's own public deployment holds synthetic data only.

## Backup and restore

**A signed registry requires forward repair.** Keep the original database, registry
exports, signed heads, trust entries and client pins together with the incident evidence.
If the registry has signed a log head, or you cannot establish whether it has, keep
the registry and its signers isolated. Repair the current history with a compatible
release. Do not restore a registry snapshot over it, even one from before the log
existed. A registry `/3` dump has no record of the heads signed after the move to
`/4`. Repeating that migration with the same origin and keys could sign a second
history. Removing the key, changing the name by hand or clearing client pins does
not repair the history. The engine's `log reopen` handles only the engine log.
The one-machine site's `restore` and `rollback --restore` refuse this path. There
is no supported registry reopen in this procedure. A same-mark binary switch
that preserves the database can still be used.

Back up the whole of the database the server writes (`DATABASE_URL`). The chain, the decisions,
the holds, the keys and the memberships are all in it.

| Database | Back up | Restore |
|---|---|---|
| SQLite | `sqlite3 var/mendari.db ".backup 'mendari-backup.db'"` (consistent while the server runs) | stop the server, then move `var/mendari.db`, `var/mendari.db-wal` and `var/mendari.db-shm` aside together and keep them (they are the incident's database: a running server keeps the last two beside it, the -wal holding commits not yet in the file, and a crashed one leaves them, which SQLite would otherwise replay onto the backup), then copy the backup to `var/mendari.db` |
| Postgres | `pg_dump --format=custom --file mendari.dump "$DATABASE_URL"` | into an empty database: `pg_restore --no-owner --dbname "$RESTORE_URL" mendari.dump` |
| Neon (the hosted deployment) | Neon keeps the database's history | create a **new branch** from a point in time and use its direct (unpooled) address as `$RESTORE_URL` for the steps below; only then point the deployment's `DATABASE_URL` at it and redeploy. Never restore the branch `DATABASE_URL` serves in place while the deployment runs: it would serve the restored rows (keys revoked since, holds set since: gone) before anything below is done. If you must, pause the deployment first |
| The one-machine install with its continuous archive on | `./mendari-site archive` says how far it is whole | `./mendari-site recover [--to TIME]` does steps 1 and 2 below itself, except the comparison with your last signed checkpoint. Step 3 is yours ([the install guide](../guides/install-at-your-site.md#recover-from-the-archive)). If the database is lost and `recover` cannot replay the archive, `./mendari-site archive off --yes`, then `./mendari-site start` and `./mendari-site restore` of the last nightly backup |

In every case, keep the incident's own database (moved aside, the old branch, the old server):
it holds what was done after the backup, which the steps below need.

Treat SQLite files, sidecars and earlier backups as sensitive even after an erasure.
Mendari enables `secure_delete=ON` on each new SQLite file writer to overwrite freed
space in the pages it changes. Before a completed checkpoint, the main file may
still contain the previous page. The write-ahead log can also hold an earlier
frame until it is truncated or removed. A reader can delay that checkpoint.
This setting cannot clean up earlier copies or establish deletion from physical
media. Reconcile erasures made since the backup before reopening a restored store.

Keep each day's signed checkpoint outside the database. With `MENDARI_CHECKPOINT_KEY` set, the
server publishes it at `GET /api/audit/checkpoint`: fetch it daily, for example
`curl -s https://<host>/api/audit/checkpoint > checkpoint-$(date +%F).json` (`--against` reads
that answer as it is, or the statement alone), and keep the copies. Publish the public key
somewhere of your own as well.

After a restore, **before serving from it**:

1. Stop automation and sign everyone out on the restored database: its holds and sessions are
   the backup's, not the incident's. A backup an older release made holds that release's
   schema: serve it with that release, or bring it up to the release you serve it with first
   (`mendari migrate --db "$RESTORE_URL"`, with that release): until then this release writes
   nothing to it ([Upgrades and going back](upgrades.md)).

   ```bash
   mendari automation hold --all-orgs --reason "restore, incident 7" --db "$RESTORE_URL"
   mendari access end-sessions --kind all --reason "restore, incident 7" --db "$RESTORE_URL"
   ```

2. Verify the whole chain against the last signed checkpoint from before the backup (pick it by
   date and by head), with the public key:

   ```bash
   mendari audit verify --db "$RESTORE_URL" --against checkpoint-2026-10-07.json --public-key <key>
   ```

   It fails if anything in the chain was changed, and also if the chain was rewritten from before
   that statement or cut short of it (`reason: statement`).
3. **Re-apply what was done after the backup.** A restore brings back everything undone since,
   in the unsafe direction too. List it from the incident's database (or, if that is gone, the
   security log for the window):

   ```bash
   mendari audit export --administrative --since <the backup's time> --db <the incident's database>
   mendari audit export --since <the backup's time> --db <the incident's database>
   ```

   The time is ISO 8601, in UTC unless it gives its offset: a backup the one-machine install
   made carries it in its name (`mendari-20261124T020000Z.dump` is
   `--since 20261124T020000Z`). A time the command cannot read is refused, never taken as an
   empty list.

   Read the incident's database with a release that opens it. After going back across a mark
   (a restore of the backup made before an upgrade that migrated the database), that is the
   newer release, the one that migrated it: the release you went back to refuses it (`This
   database was made by a newer Mendari`). On the one-machine install the incident's database
   is the one the restore kept beside the restored one, `mendari_before_<time>` on the same
   database server, and the restore ends with both commands written out for it, to run in the
   install's folder, with the newer image after `./mendari-site rollback --restore`:

   ```bash
   MENDARI_IMAGE=<the newer image> docker compose run --rm --no-deps -T engine sh -c 'mendari audit export --since 20261124T020000Z --db "postgresql://mendari:$POSTGRES_PASSWORD@postgres:5432/mendari_before_20261124093000"'
   ```

   Then, on the restored database:
   - keys and clients revoked (`key.revoked`, `client.revoked`): revoke them again
     (`mendari access revoke`);
   - keys rotated (`key.rotated`) and clients' key sets replaced (`client.keys_replaced`):
     revoke the old ones, and make or replace them again (the Access view);
   - automation approvals revoked (`governance.revoked`): revoke them again (the Decision Card);
   - memberships removed or roles lowered, invitations revoked: again (the Access view);
   - holds set: set them again;
   - everything erased since the backup (inputs, notes, what retention erased, the texts of a
     grading round that closed): erase it again from the incident's database, with one command.
     The incident's database is only read. See what it would do first, with `--check`:

     ```bash
     mendari recovery erasures --check --db "$RESTORE_URL" --from "$INCIDENT_URL"
     mendari recovery erasures --apply --db "$RESTORE_URL" --from "$INCIDENT_URL"
     ```

     It finds the last event both chains hold, and erases each item the restored database keeps
     and the incident's has erased, chained with the same reason as `mendari:restore`. Run it
     again after an interruption: what is done is not done twice. A round closed since is closed
     again over the grades the restored database holds, so its report can differ. It stops and
     erases nothing when the two databases are not the same one's history (`erasures_unknown`), or
     when the incident's audit trail cannot be read: erase again by hand then what was erased since.
     `mendari audit export` cannot list it either then: go by your own record of the requests, or by
     a trail exported since the backup and kept elsewhere. The next retention run takes what is
     past its days.
     Its audit trail is what counts: an item it says was erased is erased again although the
     incident's database has since lost the row. Where it is damaged, and only some rows cannot be
     read, the command says so and goes by the audit trail (`kept_is_damaged` with `--json`).
     Retention's event for a grading round gives a count, not the texts: where fewer than all were
     erased and their rows are gone, it names the round (`rounds_uncounted`) and leaves its texts.
     Close that round, or let the next retention run take them.
     What the incident's database lacks with no event that says it was erased, as after an accidental loss
     of rows, is not taken for erased: the restored database keeps it, and the command lists it
     (`unexplained` with `--json`). Erase by hand what should be gone, on the one-machine install
     only once the restore has ended. Where the incident's database was itself put back
     from a backup, it says that it does not have all that was
     erased. Where it ends where this backup does, nothing was done in it since, unless it is such a
     copy itself. Erase the rest by hand, from an older copy of the database if there is one (on the
     one-machine install an earlier `mendari_before_<time>`).
     Two things no event names, so the command does not either: an improvement dataset that holds an
     erased input, and the address of an invitation that ended more than 30 days ago. The next
     retention run on the restored database empties both again; run it at once with `mendari phi
     purge --db "$RESTORE_URL"` (on the one-machine install, once the restore has ended). Until then the dataset is refused to everyone, and administrators
     see the address. An invitation that the restore made open again keeps its address until 30 days
     after it expires: revoke it again.
     Where the deployment has a [recovery journal](../decisions/ADR-0042-erasures-survive-a-restore.md),
     leave `--from` out if no incident's database is left: the same command, with the
     engine's `MENDARI_RECOVERY_*` settings and every engine stopped, erases again from the
     journal. Until then every engine on the restored database answers `503`
     (`erasures_pending`) to all but health, readiness, sign-in and the System view, and serves
     again by itself once it is done. **`--apply` gives the journal to the database it is run on**, a
     new branch of a hosted database too: an engine still on the original then answers `503`
     (`erasures_pending`). Stop every engine on both first. To go back to the original, run the same
     command on it, with every engine on either stopped. `erasures_unknown` means that the journal cannot say:
     `--check` names why (a setting missing, the custodian not answering, `token` where it
     answers and refuses `MENDARI_RECOVERY_TOKEN`, a journal altered or
     of an older generation than the database's, or `not_enrolled`: neither the database nor the custodian
     knows of a journal, which is so before the enrolment, and for a backup from before it once the journal is
     lost). Put that right. Only when the journal is lost for good, **acknowledge that first, then
     erase by hand**. Until a person acknowledges it, every erasure is refused, those by hand too:

     1. set a new custodian, with the same keys if you have them, and begin a new journal there:
        `mendari recovery erasures --db "$RESTORE_URL" --acknowledge <code> --by <you>`;
     2. on the one-machine install, in the middle of a `restore` or `recover`: resume it
        (`./mendari-site restore --resume`, or `recover --resume`) and let it end. Erase nothing by hand before that: the
        restore could then never be resumed;
     3. erase again by hand, at once, what you know was erased since the backup (the next point).
        The database is served from the acknowledgement on, with what you have not erased yet.

     On the one-machine install `restore` and `recover` ask the journal themselves, before they start
     anything. After `rollback --restore` do it by hand, as next.

     **A backup from before the journal was begun** lacks more than the journal knows: what was
     erased between the two is in no journal. `--check` and `--apply` say `journal begun after the
     backup` then, before the database is recovered or with the backup's last event (`--anchor`), and
     so does the end of the site's restore. So is a backup from before a journal that took a lost one's place,
     with the same keys or not. `it cannot be told` means that a part of the journal
     since the backup cannot be read: act as if it was begun after the backup. Erase that again by hand, from the
     incident's database if you have it (`--from`);
   - with no incident's database left, or a release without that command (0.6.0 and earlier):
     erase each again by hand (`mendari phi erase --decision <id>`, `mendari notes erase --id <id>`,
     with the same reason; a note's id is the `note_id` detail of its event, and 0.5.2 and earlier
     export only the decision's), then `mendari phi purge --db "$RESTORE_URL"` for those past
     retention. A note is a reviewer's or a rater's, an action's arguments, or a text an agent
     wrote that was held for review: erasing a decision's input erases all of its own.

   The backup you restored still holds what was erased after it was made, and so does each copy
   of it. On the one-machine install the jobs delete a daily backup after `BACKUP_KEEP_DAYS`, but
   never the last upgrade's own backup for its age: delete that one yourself once nobody will
   restore it. Drop the incident's database too once the incident is closed
   (`./mendari-site forget mendari_before_<time>`).
4. Record a checkpoint on it, **without** `MENDARI_CHECKPOINT_KEY` in that command's
   environment: `mendari audit checkpoint --db "$RESTORE_URL"`. A statement for today may
   already be published, and the next day's scheduled job signs the next one.
5. Point the deployment at it, then lift the restore's hold once the cause is understood.

Decisions made after the backup are lost with it, and so are their chain events. The
integrations that sent them get errors for the ids they hold, and the people who reviewed them no
longer see them. Every signed statement published after the backup no longer verifies against
the restored chain (`reason: statement`): record the restore point (the backup's time and the
restored head) and those statements' dates in the incident, and tell whoever keeps copies. Tell
the organizations affected.

**The log over the audit trail** ([ADR-0039](../decisions/ADR-0039-the-log.md)) goes back with the
chain. Its heads signed after the backup were for events the restored chain no longer holds: a
head the log signs from the restored database at a size one of them had is a second, different
head of the same log, and whoever holds the first can show both. So when the backup is older
than the newest head anyone may hold (a receipt, an export, a witness), restore the deployment
**without `MENDARI_LOG_KEY`** (and `MENDARI_LOG_NEXT_KEY`): the log keeps making leaves and signs
none. Record the restored size and the newest head published before in the incident. Then,
with every engine still stopped, open a log of a new name on the restored database:

```bash
mendari log reopen --new-log --engines-stopped --db "$RESTORE_URL"
```

It replaces the log's rows (leaves, tiles, heads, the checkpoint of the integrator's walk) with a
new log whose first leaf, the bridge, names the restored chain's last event, under a new name
(`MENDARI_LOG_ORIGIN` where it is set, which must then differ from the old one, else one drawn
anew), and chains `log.reopened`, which names the old log, its size and the new one: the new
log's first event, so whoever holds it reads which log it replaced. Nothing chained is changed.
It is refused while an engine is writing the log, and while one said it ran in the last three
minutes (`log.alive`) unless `--engines-stopped` says every engine is stopped: stop them first.
It prints the new name as a line, `MENDARI_LOG_ORIGIN=<new name>`: set it on every instance
(an engine signs only the log that setting names; `mendari-site restore` writes it into `.env`
for you), and record it in the incident, beside the old. The key can stay (each head
names its log, so nothing the new log signs verifies as the old one's); if it may have leaked,
rotate it ([Rotating a key](#rotating-a-key)). Then start the engines with `MENDARI_LOG_KEY`: the
first head covers the new log. An engine left running through it holds the old log in memory and
signs nothing (`log.untrusted`) until it is restarted. Clients that held a head of the old log
keep it; tell them the new name ([ADR-0039](../decisions/ADR-0039-the-log.md), point 12).

Backups of a deployment in PHI mode `encrypt` hold its sealed inputs and notes (reviewers'
notes, actions' arguments and the texts agents wrote that were held for review): keep them as
protected as the database, delete them with its retention, and keep the PHI keys they were
sealed with until the last backup that needs them has expired
([Deploying with real patient data](../deploying-with-phi.md)).

The restore is tested in CI, on SQLite and on Postgres, with these commands
(`tests/test_restore.py`).

## Starting over

Mendari opens only a database a release of it made, or an empty one. When the engine makes its
tables it marks them, in the same transaction (`settings` row `schema`: `mendari-engine/6`;
0.5.0 to 0.5.2 wrote `/5`, and 0.4.0 to 0.4.2 `/4`). The registry uses the `schema` row in `hub_meta`.
Its current mark is `mendari-registry/4`. Releases 0.4.0 through 0.5.0 wrote
`mendari-registry/3`. Every open checks the writer and catalog. The engine and
registry can share one database and migrate in separate transactions. After a
failed or interrupted migration, keep admission closed and verify both marks.
If the registry has signed a head or signing is uncertain, preserve the history
and repair forward. See [Upgrades](upgrades.md#from-050-to-051).

- **"This database was made by a pre-release version of Mendari and cannot be read or
  migrated."** The tables are there without the mark: a version from before the first release
  made them. Nothing in them is read or changed, and no release migrates them. Give the server
  an empty database, as below.
- **"This database was made by a newer Mendari."** The mark names a later schema than this
  release's. Run that release, or a later one, on it. Going back to this release is a restore
  of a backup this release made ([Backup and restore](#backup-and-restore)).
- **"This database's mendari-engine schema is /5, older than this release's /6"** (readiness:
  `not_migrated`). An older release made it, and nobody migrated it: this release reads it and
  writes nothing. Stop every engine of the older release, back it up, and run `mendari migrate
  --db "$DATABASE_URL"` ([Upgrades and going back](upgrades.md)). Nothing needs starting over.
- **"this database was migrated to mendari-engine/6: stop this engine and run the release that
  writes that mark"**, in an engine's error, or **`WriterFenced`** (readiness: `fenced`). A
  newer release migrated the database under this engine: retire it and run that release.

Keep the old database if anything in it may still be wanted: no release reads it again. Then
give the server an empty one:

| Database | An empty database |
|---|---|
| SQLite | stop the server, move `var/mendari.db`, `var/mendari.db-wal` and `var/mendari.db-shm` aside together, and start it again: it makes a new `var/mendari.db` |
| Postgres | a new database (`createdb`), with `DATABASE_URL` pointed at it. Or empty the one in use, over its direct address: list its tables (`psql "$DATABASE_URL" -c '\dt'`) and check that they are all Mendari's (the engine's, the registry's `hub_*` and `rate_limits`); then `DROP SCHEMA public CASCADE; CREATE SCHEMA public;` if the role owns the schema, or `DROP TABLE <table> CASCADE` for each table listed |
| Neon (the hosted deployment) | as Postgres, on `DATABASE_URL_UNPOOLED`. Neon's preview branches and its history window still hold the old rows: delete the branches made before, and decide whether the history may keep them |

The first start on the empty database (or, hosted, the first request after a redeploy, such as
`/api/health`) makes and marks both schemas. Nothing of the old database comes with it: make the
first administrator, the organizations, keys and clients, and the registry's namespaces again
(`mendari access bootstrap`, `mendari registry claim`), and discard the signed checkpoint
statements of the old chains, which nothing verifies against any more.

## Rotating a key

Three keys are rotated by hand. The first two each have a step a retry can cross
([ADR-0037](../decisions/ADR-0037-the-retry-contract.md)); the third, the log's, has a step that
keeps the log signing.

- **The input hash key** (`MENDARI_INPUT_HASH_KEY`). Idempotency keys are stored only as a hash
  under a key derived from it, and the engine keeps no previous one: after the rotation a key
  sent before it is not found, so a request resent across it (a decision, an action asked for,
  a start, a hold) is done again as a new one. Set the new key on every instance at once, in one
  deploy, while keyed traffic is quiet (no evaluation job, the runners paused), so that no
  instance answers with the other key during a rolling deploy; then let the runners go on. The
  rest is as [Deploying with real patient data](../deploying-with-phi.md) says (a new hash epoch,
  chained). If the key leaked, rotate at once regardless, and expect any request in flight to be
  done twice where its caller sends it again: check the review queue and the actions released in
  that minute.
- **The release key** (`MENDARI_RELEASE_KEY`). Runners pin it from
  `/.well-known/mendari-release-keys` and follow a new key only through its introduction. Run
  `mendari release-key rotate` with `MENDARI_PUBLIC_URL` as the server has it; set the
  introduction it prints as `MENDARI_RELEASE_NEXT_KEY` on every instance first, and wait ten
  minutes (a runner reads the set again for an unknown key at most once a minute); then set the
  new `MENDARI_RELEASE_KEY` with `MENDARI_RELEASE_PREVIOUS_KEYS`. A runner that pinned the old
  key and was down for the whole 30 days the old key stays published cannot follow: it refuses
  every token (`unknown_key`) and is pinned again by hand. A key that leaked: rotate the same
  way, without the ten minutes' wait, and look at the actions started in the leak's window
  (the System view's starts, `action.started` on the chain); a token lives 60 s at most.
- **The log's key** (`MENDARI_LOG_KEY`, [ADR-0039](../decisions/ADR-0039-the-log.md), point 4).
  Make a new one (`openssl rand -base64 32`) and set it as `MENDARI_LOG_NEXT_KEY` on every
  instance beside the key in force, and restart them: each then signs with whichever key is in
  force. Run `mendari log rotate-key --db "$DATABASE_URL"` with both settings in its environment:
  it writes the new key's introduction, signed by both keys, as the last leaf of the next batch,
  and says when it is in force. Then set `MENDARI_LOG_KEY` to the new key, remove
  `MENDARI_LOG_NEXT_KEY`, and restart. An instance that holds only the old key once the new one
  is in force signs nothing (`log.untrusted`), so do the first step everywhere first. A log takes
  256 introductions in its life; the command refuses one more. A key that leaked: rotate at once,
  and tell whoever holds heads (receipts, exports) that heads signed by the old key past the
  introduction's size are not the log's.

### Rotating an engine key with a hosted archive

Keep the original public root and the independent mapping key unchanged.
Supply the same archive settings and a fresh production identity through a
private pipe to `mendari log rotate-key --archive-token-stdin --db "$DATABASE_URL"`.
The command must verify the independent history before writing an introduction.
It reads the checkpoint and what is prepared after it, not the history below. Run
it only after a scheduled job has answered `"more": false` under `archive`, which
says that this deployment has checked the archive up to its checkpoint.
Wait for a successful export containing that introduction and compare the new
head with a client-held head. Keep the old and new public evidence. If a restore
requires a new origin, preserve the old prefix and prepare a fresh one under
the [hosted archive procedure](log-export.md#hosted-archive-on-s3).

## The firewall (the owner's)

The hosted deployment's per-address limit on `/auth/` and `/smart/` is in log mode
(`deploy/vercel/firewall-rules.json`). The owner enforces it after a week of logs. The results of
that week (dates, peak requests a minute per address, anything it would have refused) are
recorded here when they do.

## Afterwards

Write down what happened, when, what was done and what will change. Include the chain's head
before and after, and any signed statements a restore superseded. Lift holds only once the cause
is understood.
