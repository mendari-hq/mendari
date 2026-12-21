# Upgrades and going back

A release that changes what Mendari keeps in its database raises the database's **mark**, and
the database then refuses what an older release chains (its decisions, reviews, actions and
the rest of its audit trail). An upgrade across a mark is forward only: going back is a restore
of a backup made before it
([ADR-0028](../decisions/ADR-0028-an-older-writer-is-refused-by-the-database.md)).

**What is tested.** The compatibility suite uses only the latest published release,
currently 0.6.0. Earlier migrations, the one from 0.5.2 (`/5`) included, are tested on
databases built in each historical layout. From an older release, try the upgrade on a
restored copy of your database first and keep the backup. The sections below record what
was checked at release time.

## The mark

Each store marks its schema in the transaction that makes it: the engine's `settings` row
`schema` (`mendari-engine/6`; 0.5.0 to 0.5.2 wrote `/5`, 0.4.0 to 0.4.2 `/4`), and the registry's `hub_meta` row `schema`
(`mendari-registry/4` with the registry log, `/3` on 0.4.0 through 0.5.0). Every open reads the mark first:

| The mark is | A release of Mendari |
|---|---|
| its own | opens the database and writes to it |
| older than its own | opens it to read only, and writes nothing, until the database is migrated by name (below) |
| newer than its own | refuses it at open, read-only commands included: `This database was made by a newer Mendari` |

**The fence.** Every event a release chains names the mark it writes (the chain table's
`writer` column, which no event's hash covers), and the database refuses one that names
another, or none, as an older release's does: a trigger before insert on the chain's table
(`audit_events`, and the registry's `hub_events`), on SQLite and Postgres. Nothing of the
refused transaction is kept, and the error the older release meets says what to do: `this
database was migrated to mendari-engine/6: stop this engine and run the release that writes
that mark`.

So an engine of the release before that is still running when the database is migrated makes
no decision, review, action, held text, note, hold or approval there any more: each is
chained, and its whole transaction is refused. It is not stopped, though, and what it writes
outside the chain goes on until it is: sign-in sessions, a user's profile, OAuth tokens,
rate-limit buckets, usage counters, alert deliveries and the alerts they post, the scheduled
jobs' records, checkpoints, capability versions and the agent store's upload parts. Stopping it
remains your step (below).

## Layout recognition

Before opening a database, the reader compares its physical layout with the
catalogs included in the installed package. Each writer mark has an initial
layout. An absent layout marker means that initial layout only if the objects
agree. The check includes columns, indexes and the trigger that enforces the
writer mark. A mounted engine and registry share a rate table but have separate
marks.

New stores and ordinary upgrades use layout zero. At `mendari-engine/6` that
layout holds two indexes for an organization's pending queue. A
`mendari-engine/5` store had them only at its revision 1, a prepared catalog
on SQLite or Postgres. Migrating a `/5` store to `/6`, by name, adds whichever
index it lacks and deletes its layout marker, so both `/5` layouts reach
one catalog. A start never adds them.

An equal mark with a missing index or a changed trigger now stops the open.
The check does not rebuild objects as a side effect. Use `mendari migrate
--check` with both stores in scope and compare the reported discrepancy
with the last verified backup before intervening. Keep unrelated tables and
views in a different schema. Never change a mark by hand to force an open.
An empty database can still be initialized normally. When adding a store to
an existing installation, the existing store must match its entire catalog.
When the registry is mounted and startup migration is enabled, the engine
and registry are checked together before either store changes.

### Check the intended deployment

For a shared engine and registry, run the following against the serving database.

```sh
mendari migrate --db "$DATABASE_URL" --check --json --expect-stores both
```

Use `engine` or `registry` instead of `both` for a single-store deployment.
Without an expected set the report is an inventory and always returns
`ready: false` for the deployment and each store. Use an explicit set with
the deployment's signing configuration
to check availability of the enrolled keys. Both modes compare each latest
signed head with its stored size, timestamp and root. Before an opening they
also check whether the existing events can enter the log and whether the
registry can establish its initial public statements. The check writes no
rows or schema objects.
On Postgres, add `--check-direct` to compare the serving target with
`DATABASE_URL_UNPOOLED`. The direct transaction must observe a randomly
chosen transaction lock in the same database and the same schema as the
serving transaction. Both transactions roll back after the check.

The `mendari.migration-check/1` report gives each store's observed and target
catalog, required steps, drain and rollback conditions. A missing or unexpected
store, a damaged catalog, inconsistent signing evidence or a failed probe
blocks the plan. Unexpected object names and driver errors stay out of the
report. A successful dry run can still require migration. In that case the
command returns zero with `ok` true and `ready` false. Use the same options
with `--expected-plan` and the prior `plan_sha256` to detect drift before
proceeding. Refresh the plan after the planned migration.

The database and role digests identify an observation. They do not prove
independent deployment ownership, revoked credentials, a recoverable backup
or permission to activate a writer. The rehearsal controller remains offline.
This release grants no activation through `migrate`.

For a mounted registry, check both `checks.database` and `checks.registry`
at `/api/health/ready`. A known refusal overrides a cached success. The
probes share one timeout and a skipped probe says `unchecked`. Liveness
remains independent. The health endpoint checks marks, while the dry run
and the opening check inspect the full catalog.

## Upgrading

The order, wherever Mendari runs:

1. **Stop every engine of the older release** that serves the database: from the migration on,
   the database refuses what they chain, they go on writing what is not chained (above), and
   they cannot open it again.
2. **Back the database up** (the [incident runbook](incident-runbook.md#backup-and-restore)
   says how). This backup is how you go back.
3. **Migrate it by name**, with the new release:

   ```bash
   mendari migrate --db "$DATABASE_URL" --check   # says what it would do, writes nothing
   mendari migrate --db "$DATABASE_URL"
   ```

   It migrates every store the database holds (the engine's, and the registry's where its
   tables are), each in one transaction under its own lock, and says what it did, a line a
   store as soon as each is done (`mendari-engine: migrated from /2 to /3`): a store migrated
   before another one's migration refused stays migrated. A second run finds nothing to do.

   **What the migration locks, and for how long.** On Postgres the `/2` to `/3` migration runs
   in one transaction under the schema's advisory lock, taking `ACCESS EXCLUSIVE` on
   `decisions` (four nullable `TEXT` columns, catalog-only, followed by one heap scan to build
   the partial index `decisions_workflow_run`, which is empty on existing rows) and on
   `audit_events` (to replace the fence trigger, and on `/1` to `/3` to add `writer`). Measured
   on Postgres 16.16 with realistic ~1.5 KB decision records (~2 GB per million rows), the
   `/2` to `/3` migration holds those locks for about **1.6 seconds per million decisions**
   (0.15 seconds per million compact rows; longer on cold or network-attached storage).

   **A reader holds it back, 5 seconds at most.** Because those statements take `decisions` and
   the chain's table whole, the migration waits for every transaction that is reading either
   (a verification or an export reads them in one transaction until it ends), and while it
   waits, every other reader of that table queues behind it (readiness's read of the mark among
   them, so readiness may say `unreachable` on every instance) and every chained write of every
   engine waits for the schema's lock it holds. So it waits 5 seconds at most for a table (the
   lock's bound, `MENDARI_DB_LOCK_WAIT_S`:
   [Every wait is bounded](../decisions/ADR-0029-every-wait-is-bounded.md)), then changes
   nothing and says which table was held: `The migration of mendari-engine waited 5 s for a
   table and gave up, so nothing of mendari-engine was changed: another transaction holds
   decisions ...` (or `audit_events, the chain's ...`). Run it again once that reader has ended
   (on a busy deployment, run it outside the scheduled checkpoint and any verification or
   export). SQLite's readers never hold it back.

   **The log's name is fixed here.** The `/4` to `/5` migration adds the tables of the signed log
   over the audit trail ([ADR-0039](../decisions/ADR-0039-the-log.md)) and opens it: it alters no
   table, reads only the chain's last event, and writes the log's name (its origin), which never
   changes afterwards. The name is `MENDARI_LOG_ORIGIN` where it is set, else
   `<host>/mendari/log/<8 hex digits>` of `MENDARI_PUBLIC_URL` (`localhost/...` without it), the
   digits drawn at random by the migration, as the process that migrates has them: run the
   migration with the settings the server has. The digits keep two databases migrated alike (a
   staging made from a backup of production, and production) from naming their logs alike.

   **With a key, set the name before this migration.** An engine with `MENDARI_LOG_KEY` signs
   only the log `MENDARI_LOG_ORIGIN` names, and refuses to start with the key and without the
   name. So a deployment that signs its log sets `MENDARI_LOG_ORIGIN` beside the key, on every
   instance and for the process that migrates, before it runs this migration, which then names
   the log from it. A name drawn by default and never written down would have to be read back
   from the database (`SELECT value FROM settings WHERE name = 'log.origin'`). Use a name no
   earlier log of the deployment had: a database restored to before this migration and migrated
   again opens a new log, and the same key over the same name would sign two histories of one
   log. `mendari-site upgrade` does this for you (it draws the name anew whenever the migration
   opens the log), and its restore takes the name out of `.env` when the database it restores
   holds no log.

   It also reads every event of the chain once, in its transaction, for the case below: about 6
   seconds a million events on Postgres (1 on SQLite; measured with compact payloads, so longer
   with full decision records), during which chained writes wait, as for the steps above.

   **An organization's id the log cannot hold stops the migration.** A leaf of the log holds an
   organization's id of 255 bytes of UTF-8 at most, with no U+0000. Claims mode took any id from
   the identity provider before 0.5.0. The events already chained never become leaves, but
   every event 0.5.0 would chain about such an organization (a review's resolution, a
   retention purge, a key's revocation) would be refused, so if the chain names one, the
   migration changes nothing and says how many events there are and how long the first id is
   (never the id itself): `This database's audit chain holds 3 events whose organization's id no
   leaf of the signed log can hold: longer than 255 bytes of UTF-8, or holding U+0000 or a lone
   surrogate (the first is 300 bytes) ...`. In practice none does: ids come from an identity
   provider, which names organizations in a few dozen printable characters. If it happens, keep
   running the release you have, and open an issue with the message: the chain cannot be
   rewritten. 0.5.0 also refuses such a claim at sign-in (`organization_unfit`), so that
   organization's people could not sign in to it anyway.
4. **Start the new release.**

Only a named step migrates. A server started on an older database does not migrate it: it opens
it to read only, says why on readiness (`checks.database: not_migrated`, `503`) and in its log
(`store.not_migrated`), answers every write with a `503` whose `detail` names `mendari
migrate`, and records nothing. It stays so until it is restarted, even once the database is
migrated: restart it then. Reads answer only where reading writes nothing, so in practice
little does: with sign-in on, signing in, a session's refresh and a rate-limit bucket are
writes, and an agent's first use in a process records its deployment, so most routes answer
`503` and nobody can sign in; in open mode with the rate limits off, reads answer. Read the
state from readiness and the log, not the console. A command that writes (`decide --db`, `automation hold`, `audit
checkpoint`, `phi purge`, `mcp`, ...) refuses with the same words, before a provider sees
anything; a read-only one (`audit verify`, `audit export`) reads what the older schema holds.
`MENDARI_MIGRATE=on`, which made a server of 0.2.1 to 0.5.2 migrate when it started, is still
taken and has no effect on an existing store: the server says so in its log. Take it out. An
empty database is still made by the first start on it.

**The one-machine install** runs the checks with `./mendari-site upgrade --check`
and performs the upgrade with `./mendari-site upgrade`. Both images inspect the same
Postgres database, including any registry tables even if the registry is currently
disabled. Each compatible image checks its own migration preconditions. A probe error,
an unreadable mark or disagreement about the database stops the command. The candidate
also verifies the audit trail, and the jobs check it for forks. With no migration
due, the running version serves until the new one replaces it.

If either mark must advance, the front, jobs and engine stop. The script takes a
backup with writers stopped and records its exact name and SHA-256, both image
references and local image IDs, the Postgres cluster and database IDs, and both
pairs of marks, and commitments to both configured log origins and public keys in
`backups/.upgrade`. In a pair such as `5.0`, zero means the registry
is absent. The backup and record reach disk **before** the migration runs. The
script checks both resulting marks and the database identity again before recording
the new image in `.env`.

**Interrupted migration.** The engine and registry commit separately. A failed command
or a lost reply can leave either step complete. Keep the services stopped. Once the
original command and migration container have exited, run
`./mendari-site upgrade --resume --check` and then `./mendari-site upgrade --resume`.
The script checks the pending record, image identities, database, marks, original
backup and public log identities. An interrupted note publication can be completed
from the pending record before migration. It accepts only the original pair, the engine advanced first, or the final
pair. It migrates only what is left. Once a store has moved it keeps the first backup.
While neither has, it takes a new stopped backup and records it in place of the first,
which stays in `backups/` until the daily jobs prune it after `BACKUP_KEEP_DAYS`. It will refuse to start
or switch releases while the upgrade is pending. See
[Install at your site](../guides/install-at-your-site.md#upgrades) for recovery steps.

**Kubernetes and on-premises** use the [deployment templates](https://github.com/mendari-hq/mendari/tree/main/deploy).
On Kubernetes, suspend the CronJob and stop the Deployment. [Suspension
leaves existing Jobs running](https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/#schedule-suspension).
Check Job and Pod ownership, including workers created before the current labels
were installed. Wait for every writer to exit before the backup. The Job in
`deploy/kubernetes/migrate.yaml` runs the migration with the new image. Keep
schedules and admission paused until both stores have been checked. A failed
Job may have committed one or both stores.

On premises, run `docker compose stop engine jobs`, verify the backup,
then run `docker compose run --rm migrate` with the new `MENDARI_IMAGE`.
Verify the result before `docker compose up -d`. Each template's header
has the commands.

**The hosted deployment** (Vercel) never migrates its database: a new deployment of a release
that raises the mark opens it read only and says `not_migrated`, in Production and in each
Preview, whatever `MENDARI_MIGRATE` says. Promote the new release whole, wait until the one
before it serves nothing (a warm instance of it would still write what is not chained, above),
make a restore point, run `mendari migrate` by name on that environment's own database, then
redeploy, since an instance stays `not_migrated` until it is started again. The steps are in
[the deployment's guide](https://github.com/mendari-hq/mendari/tree/main/deploy/vercel#the-database-upgrades-and-going-back).
A Rolling Release or a staged promotion keeps the older deployment serving part of production
on a database it cannot open once it is migrated.

### From 0.5.2 to 0.6.0

The engine's mark rises from `mendari-engine/5` to `mendari-engine/6`. The registry stays on
`mendari-registry/4`. The two releases share a retry protocol.

**Before you start, know the way back.** Once the database is migrated, 0.5.2 cannot open it.
Going back is a restore of the backup made just before the migration. It drops what was decided
since, and it brings back what was [erased since](#what-a-restore-brings-back). Where the
registry has signed a head, or may have, there is no restore: repair forward with another build
that writes `/6`.

**Make room.** A decision's record now also holds the facts its policy read, so that the decision
can be [replayed](../spec/replay.md). A record more than doubles. Allow about 1.9 GB more for each
million new decisions, before compression, and as much again in each uncompressed copy. Records
already written do not grow.

1. **Stop every 0.5.2 engine**, with its scheduled jobs and one-off commands. The migration
   fences any left running.
2. **Back the database up**, with nothing writing to it.
3. **Migrate it with 0.6.0**: `mendari migrate --db "$DATABASE_URL" --check`, then
   `mendari migrate --db "$DATABASE_URL"`, which says
   `mendari-engine: migrated from /5 to /6`. It adds the two indexes of an organization's pending
   queue where they are missing. It changes no row, event, hash or log leaf.
4. **Start 0.6.0**, and check its readiness.
5. **Scan the records** ([below](#checking-the-records-after-the-upgrade)).

On the one-machine install, `./mendari-site upgrade` does steps 1 to 4.

This upgrade was rehearsed on disposable sites with the published 0.5.2 image, by digest, and a
local build of this release: each step of the one-machine upgrade cut and resumed, a writer
started by hand against a stale backup, a refused rollback, a restore with its erasures made
again, and a forward repair beside a registry that had signed
(`tests/test_upgrade_rehearsal.py`, as it stands at the tag `v0.6.0`). No deployment with real
data has been through it.

#### Checking the records after the upgrade

Every record 0.6.0 writes can be replayed, or says why not. A scan reads them all and changes
nothing:

```bash
mendari audit replay --db "$DATABASE_URL" --all-orgs --accept-legacy
```

Run it once 0.6.0 has recorded a few decisions. Its last line is a summary, with a count for each
verdict under `counts`:

| Count | What it must be |
|---|---|
| `invalid` | **Zero.** A record that was changed, or one of an older release written after the upgrade. Stop and follow the [incident runbook](incident-runbook.md) |
| `unsupported` | **Zero.** A record a newer release wrote: scan with that release |
| `unavailable` | **Zero, or explained.** A record written with no facts to replay. **Replay of decisions**, on the System view, counts them by cause |
| `changed` | **Zero** with the release that wrote the records |
| `legacy` | The decisions made before the upgrade. They hold no facts to replay and never will. The number does not grow |
| `same`, `no_policy` | Everything else |

`--accept-legacy` keeps the records from before the upgrade from raising the exit code. Without
it, every scan of a store that has some exits 2. With it, the scan exits 0 when `invalid`,
`unsupported`, `unavailable` and `changed` are all zero, 1 for a `changed`, and 2 for any of the
others or when it replayed no record at all. An `unavailable` you have explained still exits 2.

### From 0.5.1 to 0.5.2

Both releases use engine `mendari-engine/5`, registry `mendari-registry/4` and
the same retry protocol. No database migration is needed for this step.
Use the published image by digest. The normal upgrade takes a backup.
Rolling back this step can reopen the same database and keep subsequent work.

On a disposable engine site, both signed images preserved decisions, pending
reviews, a hold and keyed replies across upgrade and rollback. The site also
recovered after six interruptions to the commands. That rehearsal covered
an engine site without a registry. If you are starting on 0.5.0 or earlier,
follow the writer drain and registry migration instructions below.

### From 0.5.0 to 0.5.1

The engine stays on `mendari-engine/5`. The registry moves from `mendari-registry/3`
to `mendari-registry/4`. An engine-only deployment has no registry to migrate.
Drain old engine writers as well. Both releases can write engine `/5` and the
older retry code can release a newer worker's reservation.

1. Verify the registry against the last signed checkpoint held elsewhere. Arrange a
   maintenance window for the final backup and migration.
2. Choose the permanent registry log name. For signing, configure
   `MENDARI_REGISTRY_LOG_ORIGIN` and a fresh `MENDARI_REGISTRY_LOG_KEY`, together with
   the existing acceptance key. The [registry guide](registry.md#checking-a-version-against-the-signed-log)
   explains their roles. A copied preview database must never sign with the live key.
3. Pause admission, queued retries and schedules. Stop all old writers and reconcile
   unanswered requests, paid jobs and unfinished uploads before resuming them.
   [`mendari system outstanding`](#listing-what-is-outstanding) lists them.
   Take and verify the final backup and signed checkpoint. For a paired Postgres
   deployment, run `mendari migrate --db "$DATABASE_URL" --check --json --expect-stores both --check-direct`
   with the **serving** URL and `DATABASE_URL_UNPOOLED` set to the direct URL.
   Recheck the saved plan with `--expected-plan` after draining. This dry run does
   not attest to a drain or an unchanged chain. Independently verify the final
   checkpoint and use the verified direct target for the named migration.
   Keep the backup through the independent
   checks below. After the registry signs a
   head, restoring this backup could fork the log. Keep the history and repair
   forward. Run the new release's `mendari migrate` with the deployment's settings.
   If it reports a version with a name outside the log's
   grammar, the registry migration rolled back. Investigate the named version on
   the old release. Preserve the old archive and chain before deciding whether to
   delete it or keep running that release. Never change the version in place.
4. Start the new service. The bridge commits to the old head. Listed versions and
   withdrawals have new public statements linked to their original rows. A signed
   pull can be unavailable while the first batch catches up. Verify the old checkpoint
   again, then check the registry's signed head and pull a known listed version.
   For Mendari's hosted registry, compare the root to the
   [published trust entry hash](registry.md#checking-a-version-against-the-signed-log)
   from an independent client before distributing 0.5.1. This client requires a signed
   log on its very first pull from that registry. An older deployment cannot satisfy it.

#### Check the signed registry from a separate machine

**Before migration**, select a listed version on the old deployment. Set
`REGISTRY` to the registry base URL and `REF` to its exact
`namespace/name@version`. Save that version's public `checked.accepted`
object as `accepted.json` on the independent checking machine. Keep its capture
time and provenance with the pre-upgrade backup. Never replace it with a
record obtained from the upgraded service.

With old writers stopped, take a **final** signed registry checkpoint and keep
it outside the deployment alongside the previous checkpoint. Verify continuity
with the earlier checkpoint. A public chain head alone lacks the signature
needed here. The [registry guide](registry.md#the-chain) covers checkpoint
creation. The checker rejects a counter-signature dated after the checkpoint's
UTC day. Within one day the checkpoint cannot establish the order of the two
observations. That requires independent evidence of the earlier capture.

After migration, use the matching release's `scripts/check_registry_upgrade.py`
and install its wheel on the checking machine. The checks need no operator
token, database URL or signing key.

```bash
python scripts/check_registry_upgrade.py --release --registry "$REGISTRY" --ref "$REF" \
  --checkpoint final.json --accepted accepted.json > first.json
# During a quiet interval save the next authenticated signing job's response as scheduled.json.
python scripts/check_registry_upgrade.py --release --registry "$REGISTRY" --ref "$REF" \
  --checkpoint final.json --accepted accepted.json --previous first.json \
  --idle --scheduled scheduled.json > next.json
```

Both commands must exit zero. The first checks the public key introduction,
the bridge's inclusion in the same signed tree as the pull, and the exact
pre-upgrade chain hash. It checks the downloaded version's counter-signature
against the checkpoint's exact public key, extracts the archive to a temporary
directory and removes it afterward. It leaves installed agents and existing
pins untouched. The second requires a later signature over the same tree and
withdrawal commitment. It checks the original report against the exact signed
checkpoint, acceptance, reference, archive, trust root and signed head fields.

Save the JSON response to the authenticated `GET /api/internal/log` from the
trusted scheduler and retain its execution record outside the deployment.
Keep authorization headers out of the evidence. Require a completed run without
an alert. Its registry result must set `signed` to true, `more` to false,
`alert` to null and `leaves` to zero. The checker matches `head_sha256` to
the public signed note, including its timestamp. A saved response cannot prove
its own provenance. Confirm the job identity and time independently in the
scheduler history. Keep both reports with the independent checkpoint.

If the tree grows, retain the original observation. Verify the extension before
using it as the start of the next quiet interval. Keep writes paused for the
heartbeat. For example, with one intervening extension, run both commands.

```bash
python scripts/check_registry_upgrade.py --release --registry "$REGISTRY" --ref "$REF" \
  --checkpoint final.json --accepted accepted.json --previous first.json \
  --extend > growth.json
# Capture the next authenticated quiet signing response as scheduled.json.
python scripts/check_registry_upgrade.py --release --registry "$REGISTRY" --ref "$REF" \
  --checkpoint final.json --accepted accepted.json --previous first.json \
  --previous growth.json --idle --scheduled scheduled.json > next.json
```

For each further extension, append another `--previous` in observation order.
Retain every report. The checker revalidates all earlier signatures and their
withdrawals against the current head. A missing or replaced withdrawal blocks
the release. Only a verified idle heartbeat completes this check.

### From 0.4.2 to 0.5.0

0.5.0 raises the engine's mark from `mendari-engine/4` to `mendari-engine/5` (the tables of the
signed log, [ADR-0039](../decisions/ADR-0039-the-log.md)); the registry's stays
`mendari-registry/3`. It is an upgrade across a mark: no 0.4.x engine serves beside 0.5.0, and
going back is a restore of the backup made before it.

1. **Decide whether the log is signed, and set its settings first.** To sign it, set
   `MENDARI_LOG_KEY` (32 random bytes in base64, `openssl rand -base64 32`) and
   `MENDARI_LOG_ORIGIN` (the log's name, one no earlier log of the deployment had, such as
   `decide.example.org/mendari/log`) together, on every instance of 0.5.0 and for the process
   that migrates, before step 4: 0.5.0 with the key and without the name refuses to start, and
   the migration names the log from `MENDARI_LOG_ORIGIN` for its life. Not signing it yet, set
   neither: the migration still opens the log and draws its name (`<host>/mendari/log/<8 hex
   digits>` of `MENDARI_PUBLIC_URL`), and no head is signed until a key is set, with
   `MENDARI_LOG_ORIGIN` set then to the name the database holds (`SELECT value FROM settings
   WHERE name = 'log.origin'`).
2. **Stop every 0.4.2 engine**, its scheduled jobs too. Once the database is migrated, 0.4.2
   is fenced: a running engine has every chained write refused (`WriterFenced`, readiness
   `fenced`), and one started again refuses the database (`This database was made by a newer
   Mendari`).
3. **Back the database up.**
4. **Migrate it with 0.5.0**, with the server's settings (above):
   `mendari migrate --db "$DATABASE_URL" --check`, then `mendari migrate --db "$DATABASE_URL"`,
   which says `mendari-engine: migrated from /4 to /5`. It alters no table, adds the log's,
   writes the log's name and reads every event of the chain once; a chain that names an
   organization's id the log cannot hold stops it (above).
5. **Start 0.5.0.**

`./mendari-site upgrade` does all of this on the one-machine install: it adds
`MENDARI_LOG_KEY` to `.env` where it lacks one, and draws `MENDARI_LOG_ORIGIN` anew before the
migration that opens the log. On the hosted deployment, set both for Production and Preview
before the release is deployed, and give `mendari migrate` the same two (0.5.0 to 0.5.2 also
migrate at their start where `MENDARI_MIGRATE=on` is set; no later release does).

### Across the release that adds the row locks (0.4.0), and the two after it

0.4.0 also raises the marks, so crossing into it stops every engine anyway. In it, every write
0.4.1 moves out of the chain's lock (an upload's parts and its end, an evaluation job's slice,
an organization's pinned keys, a PHI rotation's target) also takes its row's lock and checks its
claim or size where it writes, still under the chain's lock. 0.4.1 drops the chain's lock for
those writes and relies on the row locks 0.4.0 takes: no mark rises, so the two run side by side
through a rolling deploy, each 0.4.0 write that meets a row a 0.4.1 write holds refused at once
and tried again, never kept waiting with the chain's lock held. So a rolling deploy runs only a
release beside the one just before it: **an install skips no release across 0.4.0 to 0.4.1 while
it serves**: a release older than 0.4.0 must not run beside 0.4.1. The marks do not exclude it
while it runs: an engine older than 0.4.0 is fenced only at its next chained write or readiness
check once the database is migrated (below), and until then its writes that chain nothing (an
upload's parts, a job's slice) go on, taking none of the row locks 0.4.1 relies on. Stopping
every engine before migrating across a mark is what excludes it: do that (as across any mark),
and if you must skip 0.4.0, stop every engine before 0.4.1 starts.

Two writes keep the chain's lock in 0.4.1 for this overlap: an upload's start, which counts an
organization's archives under way in parts (three at most), and the day's signed checkpoint.
Both releases take the chain's lock for them, so the count holds with both serving (no upload
past it) and neither waits for the other with the chain's lock held. 0.4.1 also takes a name
for each (the organization's uploads, the day), which it only tries under the chain's lock.

0.4.2 moves those two writes out of the chain's lock: each waits for its name
instead, outside it. Beside 0.4.1, which tries the same names, one of them holding a name makes
the other's try fail at once and try again (0.4.1), or wait for it holding no lock of the
chain's (0.4.2): the count still holds and neither waits with the chain's lock
held. 0.4.0 takes neither name. So **0.4.2 runs beside 0.4.1 only: no 0.4.0
may serve beside it**, just as no release older than 0.4.0 may serve beside 0.4.1. With both
serving, an organization could begin one upload past its bound, and 0.4.0 could wait for a
day's row with the chain's lock held, every chained write behind it. Roll out from 0.4.1; to
upgrade from 0.4.0 or older, stop every engine before 0.4.2 starts.

0.4.2 also forgets a registry site's spent nonces (those too old to be sent
again) outside the chain's lock, after the site record that spent one, where 0.4.1 deletes them
inside that record's session, under the chain's lock. It locks them only inside its one delete,
passing over any that 0.4.1's delete holds, so neither waits for the other with the chain's lock
held, and a process of it stopped at any point holds none of them.

## An engine fenced while it runs

When a newer release migrates the database under a running engine of this release, the engine
learns it at the first of: its next chained write, which the database refuses; readiness, when
something asks it (the Kubernetes template's readiness probe does every 10 seconds, and
`./mendari-site status` when you run it; the one-machine install's own healthcheck asks
liveness, which reads nothing, and on Vercel nothing asks unless a status page or a probe of
yours calls `/api/health/ready`); or a scheduled job, whose first read is the mark. Until then, what it writes outside the chain goes
on, as an older release's does (above). From then on it writes nothing: every write is a `503`
(`WriterFenced`), a scheduled job answers `503` before it posts or records anything, readiness
says `fenced` (`503`), and the security log has `writer.fenced`. It keeps running, and reads
only what reading writes nothing for (above); a restart would meet the newer mark at open.
Retire it, and run the newer release.

The log's integrator ([ADR-0039](../decisions/ADR-0039-the-log.md)) is fenced the same way, at
once: each of its turns reads the mark first (on Postgres with a share lock, which a migration
waits on), so it never writes into a log a newer release migrated. A turn under way when the
migration starts finishes first; every later one is refused (`WriterFenced`).

### Listing what is outstanding

Drain the writers and keep admission and retries paused. Before switching retry protocols
and again after restoring a backup, use the newer reader on each database you must
reconcile. With a reader that lists `--cutover` in its help, run

```bash
mendari system outstanding --db "$DATABASE_URL" --cutover
```

0.5.2 is the only release with the command but without `--cutover`: its report samples recent
events and omits fresh actions and unknown outcomes, so with that reader omit the flag and check
the complete audit history and runner records, even when the report is empty.

The command opens each store read-only and takes a separate snapshot for each. Nothing is
created, migrated or marked. The report contains ids and counts, and omits keys, inputs
and arguments. It lists

- idempotency keys not committed and not expired, by organization, route and state, with
  how many still hold a live lease.
- online actions started without a receipt or released without a start, by decision id
  and action name. With `--cutover` this includes every age and also lists starts whose
  outcome remains `unknown`. Check the original runner's records before settling them.
  A later definitive receipt for that start resolves the uncertainty.
- evaluation jobs holding a claim, with their progress and whether the claim expired.
- temporary uploads, this release's apart from an earlier release's, with part counts and
  whether each is still within its lifetime. One consumed or past its lifetime is listed but
  excluded from the outstanding count. The retention sweep removes it.
- on Postgres, how many other Mendari connections the database has, the command's own not
  counted. This is an observation, not proof that every writer stopped.

The routine report scans the action history with a one-hour grace period and excludes
actions with receipts. `--cutover` includes unresolved work immediately and implies
`--strict`. In either strict mode, exit 3 means there is work to reconcile, 1 means the
inventory failed, and 0 means none was found in the selected window. A receipt arriving
mid-scan may only appear on the next run. Repeat the scan after reconciliation.

Use `--json` for a machine-readable report. In cutover mode `effect_window` is `all`
and an organization with uncertain receipts includes an `unknown` list. A registry
in the same database is read too. Name a separate one with `--registry-db`. Check the
audit trail and runner records independently. Never infer that writers have stopped
from this report, or treat an entry as authorization to repeat an action.

## Going back

### What a restore brings back

Read this before you choose a restore. The backup holds the database as it was, so:

- **What was erased since the backup is back.** An input or a note erased after it is in the
  restored database until it is erased again. On the one-machine install, `restore` and `recover`
  erase it again before they start anything, from the database they replaced and from the
  [recovery journal](../guides/install-at-your-site.md#a-recovery-journal-on-another-machine), if
  you keep one. `rollback
  --restore` cannot, because the older image has no such command: it prints the commands that list
  those erasures. After it, or after a restore by hand, [make each again](incident-runbook.md#backup-and-restore)
  (step 3) before you lift the hold.
- **A release from before the recovery journal does not keep it.** Back on 0.6.0 or earlier, by
  either way below, an erasure is made and recorded nowhere else, and nothing on that release says so (`rollback` does, before it restarts). Erase nothing on it that can wait. Once on
  a newer release again, make a backup and delete those made before the last such erasure.
- **The backup file still holds it.** On the one-machine install the daily jobs delete ordinary
  backups after `BACKUP_KEEP_DAYS`. They never delete the last upgrade's own backup for its age:
  it stays until another upgrade backs up with writers stopped. Delete it yourself to end that
  sooner, once nobody will restore it. Do the same with the copies you keep off the machine.
- **The database that was replaced is kept** beside the restored one, with the decisions made
  since the backup and whatever it held that day, until `./mendari-site forget <its name>`.
- **What was decided, revoked or held since is gone** from the database in use.

### The ways back

For a registry that has signed a log head or whose signing history is unknown,
keep the current database. The restore paths below cannot safely replace it.
Follow the [incident runbook](incident-runbook.md#backup-and-restore).

- **To a release with the same mark** (a patch that changed no table): run it. On the
  one-machine install, `./mendari-site rollback`.
- **Across a mark:** the older release cannot open the database any more, and must not write to
  it under rules it does not know. Going back is a restore of the backup made before the upgrade,
  which drops what was decided since. On the one-machine install, `./mendari-site rollback`
  checks both stores and refuses an incompatible return before changing anything.
  `./mendari-site rollback --restore backups/<the backup the upgrade made>` requires
  the exact images and dump recorded by the upgrade. It asks for confirmation,
  verifies the staged database with the previous image, restores and starts it with
  automation held, then prints the commands to list what to re-apply from the
  database it kept, using the newer image, and across a retry change the
  [outstanding list](#listing-what-is-outstanding) of that database
  ([the runbook](incident-runbook.md#backup-and-restore), step 3). Elsewhere: restore
  the backup into a new database ([the runbook](incident-runbook.md#backup-and-restore)) and
  run the older release on it.
- **On the hosted deployment** (Vercel), never go back across a mark by the platform's means:
  Instant Rollback, a Rolling Release or a staged promotion would leave production on a
  deployment that cannot open the database (`This database was made by a newer Mendari`), and
  every request there fails. Going back is a restore of the database to a point before the
  migration (Neon's history: a branch made from a point in time before it, given to Production
  as its database), then a deployment of the older release on it; what was decided since is not
  on that branch. Instant Rollback works only within one mark and the same retry protocol (0.5.1 and
  later). A deployment of 0.5.0 or earlier must never serve this database again: delete or
  protect it, and see [listing what is outstanding](#listing-what-is-outstanding).

A restore preserves the stored identity of an unsigned registry even if the
site originally let Mendari choose the name. The staged and active registry
origins must agree when both stores have an origin. Recovery checks the
original database using its recorded image until the swap is confirmed.
Keep both image digests available through the final verification.

A backup an older release made can also be restored under the newer release: `./mendari-site
restore` migrates it with the version that will serve it before it writes to it, and elsewhere
`mendari migrate --db "$RESTORE_URL"` does.

## What says what

| Where | What it says |
|---|---|
| `GET /api/health/ready` | `checks.database`: `not_migrated` (an older schema: run `mendari migrate`), `fenced` (a newer release migrated it under this instance), `ok` or `unreachable` |
| An answer to a write, or to a scheduled job | `503`, `error` `NotMigrated` or `WriterFenced`, `detail` saying what to do |
| `mendari migrate` | `The migration of … waited 5 s for a table and gave up`: a verification or an export held `decisions` or the chain's table; nothing of that store changed, run it again |
| The security log | `store.not_migrated`, `writer.fenced`. (`store.migrated`: a server of 0.2.1 to 0.5.2 that migrated at its start) |
| The System view | Database: attention, with the step to take |
