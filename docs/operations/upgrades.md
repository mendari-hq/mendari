# Upgrades and going back

A release that changes what Mendari keeps in its database raises the database's **mark**, and
the database then refuses what an older release writes. An upgrade across a mark is forward
only: going back is a restore of a backup made before it
([ADR-0028](../decisions/ADR-0028-an-older-writer-is-refused-by-the-database.md)).

## The mark

Each store marks its schema in the transaction that makes it: the engine's `settings` row
`schema` (`mendari-engine/2` since 0.2.1), and the registry's `hub_meta` row `schema`
(`mendari-registry/2`). Every open reads the mark first:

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
database was migrated to mendari-engine/2: stop this engine and run the release that writes
that mark`. So an engine of the release before that is still running when the database is
migrated writes nothing more to it.

## Upgrading

The order, wherever Mendari runs:

1. **Stop every engine of the older release** that serves the database: from the migration on,
   the database refuses what they write, and they cannot open it again.
2. **Back the database up** (the [incident runbook](incident-runbook.md#backup-and-restore)
   says how). This backup is how you go back.
3. **Migrate it by name**, with the new release:

   ```bash
   mendari migrate --db "$DATABASE_URL" --check   # says what it would do, writes nothing
   mendari migrate --db "$DATABASE_URL"
   ```

   It migrates every store the database holds (the engine's, and the registry's where its
   tables are), each in one transaction under its own lock, and says what it did, a line a
   store (`mendari-engine: migrated from /1 to /2`). A second run finds nothing to do.
4. **Start the new release.**

Only a named step migrates. A server started on an older database does not migrate it: it opens
it to read only, says why on readiness (`checks.database: not_migrated`, `503`) and in its log
(`store.not_migrated`), answers every write with a `503` whose `detail` names `mendari
migrate`, and records nothing; restart it once the database is migrated. A command that writes
(`decide --db`, `automation hold`, `audit checkpoint`, `phi purge`, `mcp`, ...) refuses with the
same words, before a provider sees anything; a read-only one (`audit verify`, `audit export`)
reads what the older schema holds. To have a server migrate when it starts, as a deployment with
one database per environment may, set `MENDARI_MIGRATE=on`.

**The one-machine install** does it in one command: `./mendari-site upgrade` first asks the new
image, read-only, whether the database needs migrating (`python -m mendari.install migrate
--check`), verifies the audit trail with it (read-only) and reads the settings with it. When a
store is due it stops the front, the jobs and the engine, backs up with nothing writing,
migrates with the new image (`python -m mendari.install migrate`), notes that backup for going
back (`backups/.upgrade`, which the daily jobs never delete), records the new version and
starts it; if the migration fails, the database is as it was and the version before starts
again. When none is due it backs up and starts the new version in place of the one running,
which serves until then
([Install at your site](../guides/install-at-your-site.md#upgrades)).

**Kubernetes and on-premises** ([`deploy/`](https://github.com/mendari-hq/mendari/tree/main/deploy)):
the same four steps, by hand. On Kubernetes, the Deployment and its CronJob are stopped, the
database backed up, the Job in `deploy/kubernetes/migrate.yaml` migrates it with the new image,
then the new release is applied; on-premises, `docker compose stop engine jobs`, a backup,
`docker compose run --rm migrate` with the new `MENDARI_IMAGE`, then `docker compose up -d`,
whose `migrate` step the engine and the jobs wait for. Each template's header has the commands.

**The hosted deployment** (Vercel) migrates its own environment's database when a new release
starts there: production and each preview have a database of their own (a Neon branch each).
An instance of the release before that is still warm answers a write with an error until the
platform retires it. `MENDARI_MIGRATE=off` keeps an environment's database as it is.

## An engine fenced while it runs

When a newer release migrates the database under a running engine of this release, the engine
meets the fence at its next chained write, or at readiness, which reads the mark with the
chain's table every few seconds. From then on it writes nothing: every write is a `503`
(`WriterFenced`), readiness says `fenced` (`503`), and the security log has `writer.fenced`.
It keeps running, and reads what it can; a restart would meet the newer mark at open. Retire
it, and run the newer release.

## Going back

- **To a release with the same mark** (a patch that changed no table): run it. On the
  one-machine install, `./mendari-site rollback`.
- **Across a mark:** the older release cannot open the database any more, and must not write to
  it under rules it does not know. Going back is a restore of the backup made before the upgrade,
  which drops what was decided since. On the one-machine install, `./mendari-site rollback`
  first asks the older image, with a read-only command, whether it can open the database, and
  when it cannot says so and changes nothing; `./mendari-site rollback --restore
  backups/<the backup the upgrade made>` then asks, restores that backup with the version before
  and starts it (the upgrade names the file and notes it in `backups/.upgrade`; the daily jobs
  never delete it), and prints the commands that read what to re-apply from the database it
  kept, with the newer image, the one that opens it
  ([the runbook](incident-runbook.md#backup-and-restore), step 3). Elsewhere: restore
  the backup into a new database ([the runbook](incident-runbook.md#backup-and-restore)) and
  run the older release on it.

A backup an older release made can also be restored under the newer release: `./mendari-site
restore` migrates it with the version that will serve it before it writes to it, and elsewhere
`mendari migrate --db "$RESTORE_URL"` does.

## What says what

| Where | What it says |
|---|---|
| `GET /api/health/ready` | `checks.database`: `not_migrated` (an older schema: run `mendari migrate`), `fenced` (a newer release migrated it under this instance), `ok` or `unreachable` |
| An answer to a write | `503`, `error` `NotMigrated` or `WriterFenced`, `detail` saying what to do |
| The security log | `store.migrated` (a server that migrated at its start), `store.not_migrated`, `writer.fenced` |
| The System view | Database: attention, with the step to take |
