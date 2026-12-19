# Mendari on one machine

Everything a hospital or a clinic needs to run one deployment, in this folder: the engine, its
database, its scheduled jobs and backups, and a front that serves https. The machine needs
Docker and nothing else.

```bash
./mendari-site install
```

It asks seven things only you can answer (the address people will open, your identity
provider's issuer, client id and client secret, the first administrator's sign-in address, what
your organization is called, and whether each case's input is kept) and one you may leave for
later (the agent registry you adopt agents from), generates everything else, checks the result
as the server will read it, and starts. Run it again to change an answer: a secret it generated
is never made twice, and no data is lost.

From there on the console is enough: the first administrator signs in, follows "Finish setting
up", and adopts an agent in the Agents view.

Follow the guide, which is one page: [`docs/guides/install-at-your-site.md`](../../docs/guides/install-at-your-site.md).

**Status.** Mendari is a research preview. It is not a medical device, and it is not to be used
with real patient data until its external security review is done.

## What is here

| File | What it is |
|---|---|
| `mendari-site` | The one command: `install`, `status`, `start`, `stop`, `upgrade`, `rollback`, `backup`, `restore`, `verify`, `hold`, `holds`, `lift`, `logs`, `forget`, `archive`, `recover`. `./mendari-site help` lists them. |
| `upgrade.py` | Checks each image's release, engine and registry marks and key identities. Writes and verifies the upgrade record in a separate container without network access. |
| `restore.py` | Records the restore intent before the database swap. After an interruption, `./mendari-site restore --resume` checks the original evidence and completes the outstanding protections before startup. |
| `archive.sh` | The continuous archive of the database, off until `./mendari-site archive on FOLDER`: the write-ahead log as it is written and a verified base backup a day, in a folder on another disk or a mounted share. `./mendari-site recover` puts the database back from it. |
| `docker-compose.yml` | The five services: `postgres`, `migrate` (runs once at each start: the one step that migrates the database), `engine`, `proxy` and `jobs`. Two more, `archive` and `recover`, run only for the continuous archive. Use `mendari-site`, not this file by hand. |
| `pg_hba.conf` | Who may connect to the database, in place of the image's rules: by the database container's own socket, anyone; from 127.0.0.1, where the continuous archive runs, its role alone, to read the log; everyone else with a password. |
| `proxy.conf` | The front: TLS with the certificate in `tls/`, http redirected to https, a limit per address on sign-in, and a log that never holds a query string. |
| `jobs.sh` | Every minute, the signed log's export to `backups/log/` (below). Once a day, in order: retention, the audit trail's checkpoint, the drift check (called until every organization is checked: six calls that start organizations at most, and a minute between calls while another run holds the rest, five minutes in all at most), the log's export, a backup. A job that fails is said, never passed over. |

## What an install adds

| Made by `install` | What it is |
|---|---|
| `.env` | Every setting and every generated secret, readable by its owner only. Keep a copy where your organization keeps its secrets. |
| `tls/` | `fullchain.pem` and `privkey.pem`: your certificate and its key, which you put there. With `--self-signed`, a trial certificate and a note that says so. |
| `backups/` | Nightly backups stay for 14 days. The last upgrade backup taken with writers stopped stays until the next such upgrade. The signed log's export in `backups/log/` only grows. Copy them off this machine. |

Git ignores all three.

## Upgrading

Update the whole folder together, including both Python helpers. Run
`./mendari-site upgrade --check` to inspect the stores and audit trail first.
Crossing from 0.5.0 or earlier to 0.5.1 or later requires downtime even with
only engine `/5`. Pause external traffic, retry queues and schedulers. Reconcile
outstanding requests, paid work and uploads. A retry change or store migration
stops writers and saves a verified dump and `backups/.upgrade` before switching.
Copy both off the machine and keep the exact images available locally.

Going back across this change requires the original stopped backup and loses
subsequent work. So does going back from 0.6.0 to 0.5.2, whose engine marks differ
(`/6` and `/5`). What was erased since the backup comes back with it. A signed registry or uncertain signing history requires forward
repair. After an interruption, keep writers stopped and follow
[the upgrade guide](../../docs/guides/install-at-your-site.md#upgrades).
Use `./mendari-site upgrade --resume` for an unfinished upgrade and
`./mendari-site restore --resume` for a pending rollback restore.

## The signed log's export

Every minute the jobs write the engine's newest signed head, the tiles and entries behind it and
the log's keys to `backups/log/`, once the engine has checked that the head extends the last one
written there ([ADR-0039](../../docs/decisions/ADR-0039-the-log.md), point 6). `heads.jsonl` is
only appended to, and a file written never changes, so whoever can write only the database
cannot rewrite what the folder holds. Each head appended is a line of the jobs' output
(`./mendari-site logs jobs`). Anyone given the folder and the log's trust entry
(`mendari log head --entry`) checks it on another machine, with no database:

```bash
mendari log verify --dir backups/log --entry entry.json
```

A refused export writes nothing, is alerted, and turns the jobs container unhealthy until one
passes: follow the incident runbook. The folder grows by about 2.6 GB per ten million events;
copy it off the machine with the backups. [The log's export](../../docs/operations/log-export.md)
says what it holds, how it grows, and how to send its head lines to the host's system log.

## The other ways to run

This folder is for one machine. A cluster uses [`../kubernetes/`](../kubernetes), a server
where you bring your own proxy and schedule uses [`../onprem/`](../onprem), and the project's
own hosted site is described in [`../vercel/`](../vercel). The long reference for every setting
is [`docs/deploying-with-phi.md`](../../docs/deploying-with-phi.md).
