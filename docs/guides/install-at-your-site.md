# Install Mendari at your site

One machine, one command, under an hour: from a blank server to an administrator signed in
through your own identity provider. This page is for the person in a hospital's or a clinic's IT
who runs that machine. It needs no Python and no knowledge of Mendari's internals.

!!! warning "Status: a research preview"
    Mendari is a research preview. It is **not a medical device**, and it is **not to be used
    with real patient data until its external security review is done**. Install it to
    evaluate it, on synthetic data. The settings below are the ones a deployment with patient
    data will need, so that what you evaluate is what you would run.

## What you get

`./mendari-site install` starts five things on one machine with Docker, and nothing else:

| Service | What it does |
|---|---|
| `proxy` | The only one the network reaches. It serves https with your certificate, sends plain http to https, and limits sign-in attempts per address. |
| `engine` | Mendari: the console, the API, the audit trail. |
| `postgres` | The database, never published on the machine's ports, its data in a Docker volume. |
| `migrate` | Runs once at each start, before the engine: it brings the database up to date (the engine never does), and the engine does not start if it fails. |
| `jobs` | Every minute: writes the signed log's newest head and what is behind it to `backups/log/` ([the log's export](../operations/log-export.md)). Once a day: deletes kept inputs past their retention, verifies the audit trail and records its signed checkpoint, checks each organization's agents for drift (asking the engine again until none is left), and backs the database up. |

Every service restarts with the machine, has a memory limit, and writes bounded logs that never
hold a request's body, a query string or a database statement.

## Before you start

| You need | Why |
|---|---|
| A Linux machine (x86-64 or arm64) with 2 CPUs, 4 GB of memory and 20 GB of disk | It runs everything. |
| [Docker Engine](https://docs.docker.com/engine/install/) with the Compose plugin (`docker compose version` answers) | The only software the machine needs. |
| A DNS name for the machine, such as `mendari.example.org`, and ports 443 and 80 open to the people who will use it | The address they open. Port 80 only redirects to https. |
| The TLS certificate for that name (with its chain) and its private key, as PEM files | A deployment people sign in to is never served over plain http. For a trial on a private network, the installer can make a self-signed certificate instead. |
| A client registered for Mendari at your identity provider (Entra ID, Okta, Keycloak, any OpenID Connect provider) | People sign in through it. Register a **web application** with the redirect address `https://<your name>/auth/callback` and the scopes `openid`, `profile` and `email`. Note its **issuer address**, **client id** and **client secret**. The provider must say that each person's e-mail address is verified (`email_verified`). |
| The sign-in e-mail address of the person who will administer Mendari | They become the first administrator at their first sign-in. |

## Install

```bash
git clone https://github.com/mendari-hq/mendari.git
cd mendari/deploy/site
mkdir -p tls
cp /path/to/your/fullchain.pem /path/to/your/privkey.pem tls/
./mendari-site install
```

Without `--image`, the script builds Mendari's image from the copy you cloned (a few minutes the
first time). Name a release's image by digest instead, so that what runs is exactly what was
published:

```bash
./mendari-site install --image ghcr.io/mendari-hq/mendari-engine:v0.6.0@sha256:<digest>
```

[Verifying a release](../operations/verifying-a-release.md) shows how to find that digest and
how to check, before you run the image, that it is the one the project published: its
signature, the commit it was built from, and the list of what is in it.

For a trial on a private network without a certificate, add `--self-signed`. Browsers will warn
about that certificate, and `tls/SELF-SIGNED.txt` says what it is. Replace it with your own
before anyone else uses the deployment.

The script stops with one plain line if something is missing or wrong: Docker, the certificate,
an answer the server would refuse, a database it cannot bring up to date. Nothing half-working
is left running. Correct what the line says and run it again.

### What it asks, and why

| Question | Why only you can answer it |
|---|---|
| The address people will open in their browser | Your DNS name, as `https://mendari.example.org`, or an IPv4 address. Sign-in sends people back to it, and the certificate must be for it. A name in another script is given in its `xn--` form (punycode), as your DNS provider shows it. |
| Your identity provider's issuer address | Where Mendari finds your provider's sign-in pages and keys. |
| The client id your identity provider gave Mendari | Which registered application Mendari is. |
| Its client secret | Typed hidden, written to `.env` and nowhere else. |
| The first administrator's sign-in address | Who may set everything else up. See [First sign-in](#first-sign-in). |
| What your organization is called | Shown in the console and in invitations. |
| Whether each case's input is kept, encrypted | **Yes**: inputs are sealed with a key made for this deployment, read only by reviewers and administrators, each read recorded, and deleted after 30 days. What an agent wrote for a decision that waits for review is kept the same way, for its reviewer. **No**: no input is ever stored, only a keyed fingerprint, and reviewers cannot read a case, or a text an agent wrote, in the console. This is chosen once: installing again does not change it. |

Then one question you may leave for later, by pressing Enter:

| Question | What it is for |
|---|---|
| The agent registry to adopt agents from | The https address of the registry the console searches and adds agents from: the Agent Hub's, or a registry of your own. Without one the console's Agents view has nothing to search, and the System view says so. Run the command again to give it; type `none` to have none. |

Everything else is generated or set to a safe default. Run the command again at any time to
change an answer: each question then offers what is there as its default.

**It is safe to run twice.** A secret it generated is never made again, your own additions to
`.env` are kept (`NAME=value` lines, with `export` before them or not), and no data is touched.
If `.env` cannot be read, or has lost one of its generated secrets, the script stops rather than
make a new one: a new database password would not open the database, and a new sealing key
would not open what the old one sealed.

### Without questions

For an unattended install, give the answers in a file (`NAME=value` lines, quoted as in a shell
when a value has spaces):

```bash
./mendari-site install --answers answers.env
```

```
PUBLIC_URL=https://mendari.example.org
OIDC_ISSUER=https://login.example.org/realms/clinic
OIDC_CLIENT_ID=mendari
OIDC_CLIENT_SECRET=...
ADMIN_EMAIL=ada@example.org
ORGANIZATION="St Mary's Hospital"
PATIENT_DATA=yes
```

It may also name `REGISTRY_URL` (the agent registry you adopt agents from), `TIMEZONE` (the
machine's is used otherwise), `ALERT_WEBHOOK`, `RETENTION_DAYS`, `BACKUP_KEEP_DAYS`,
`HTTPS_PORT`, `HTTP_PORT` and `SELF_SIGNED=yes`. Delete the file afterwards: it holds the
client secret.

## What it made

The script ends with a summary of what it made and where. It never prints a secret.

| In the install's folder | What it is |
|---|---|
| `.env` | Every setting and every generated secret, readable by its owner only. **Keep a copy where your organization keeps its secrets.** Without `MENDARI_PHI_KEY`, what was sealed cannot be read again. |
| `tls/` | Your certificate and key, as you put them there (or the self-signed one, with its note). |
| `backups/` | The nightly database backups stay for 14 days. The last upgrade backup taken with writers stopped stays until the next such upgrade, including a change of retry protocol. **Copy them off the machine** so a disk failure cannot take the originals and copies together. |

The eight secrets it generated, each from the system's random source: the database's password
(`POSTGRES_PASSWORD`), the key that seals kept inputs (`MENDARI_PHI_KEY`), the key of each
input's fingerprint (`MENDARI_INPUT_HASH_KEY`), the key that signs the daily checkpoint
(`MENDARI_CHECKPOINT_KEY`), the key that signs an action's release token
(`MENDARI_RELEASE_KEY`), the key that signs the log over the audit trail (`MENDARI_LOG_KEY`), the
scheduled jobs' secret (`CRON_SECRET`) and the secret that signs
alerts (`MENDARI_ALERT_SECRET`).

The defaults it set:

- **https only**, with your certificate; port 80 only redirects; a name that is not yours is
  not served.
- **Sign-in required**, with people and roles managed in the console (`MENDARI_ACCOUNTS`), and
  your organization's administrators as the deployment's operators (`MENDARI_OPERATOR_ORG`).
- **Nothing leaves your network until someone allows it**: the lists of services Mendari may
  call (`MENDARI_PROVIDER_ALLOWED_ORIGINS`) and of FHIR servers it may read
  (`MENDARI_FHIR_ALLOWED_SERVERS`) start empty. When you connect an adopted agent's service
  in the console, you are asked to allow that one address for that one agent: it must be on
  the public internet, and your allowing it is kept in the audit trail. A service on your own
  network is listed in `.env` instead ([Adopting an agent](adopting-an-agent.md#5-connect-its-service)).
- **Adopting an agent needs no terminal**: your organization's agent store is on
  (`MENDARI_AGENT_STORE`), and the registry you named is the one the console searches
  (`MENDARI_REGISTRY_URL`).
- **Limits on**, per caller in Mendari and per address on sign-in at the front
  (`MENDARI_RATE_LIMITS`).
- **A signed checkpoint of the audit trail every day**, and an alert if the trail ever fails
  to verify.
- **Backups every night**, each read back before it counts as one.
- **Restart policies, health checks and memory limits** on every service.
- **Agents from a registry are refused unless the registry counter-signed them**
  (`MENDARI_REGISTRY_COUNTERSIGNATURE`).

## First sign-in

1. At your identity provider, check that the client's redirect address is exactly
   `https://<your name>/auth/callback`. The summary prints it.
2. Open the address. You are sent to your identity provider, and back.
3. The person whose verified e-mail address is the one you gave becomes the administrator of
   your organization. Anyone else who signs in first belongs to no organization and can do
   nothing until an administrator invites them.
4. Read and acknowledge the notice (research preview, synthetic data only).
5. The console opens on **Finish setting up**: what is left, in order. Follow it.

**The first-administrator setting works once.** When that person signs in, the server makes
them an administrator and writes a mark into the database in the same step, recorded in the
audit trail. From then on the setting (`MENDARI_BOOTSTRAP_ADMIN`) gives nothing: not to the same
address again, not to another address written in its place, not after a restart or a restore
of a later backup. It also gives nothing if your organization already has an administrator.
You may leave it in `.env` or remove it. More administrators are invited from the console's
Access view; invite a second one early, so that one person's absence does not lock you out.

If the address was wrong and nobody can sign in as the administrator, run `./mendari-site
install` again with the right address before anyone has become one.

## The System view

The console's section list follows the order you will work in: **Overview** (with "Finish
setting up" while the deployment is new), then **Adopt**, **Evaluate**, **Review and monitor**
and **Administer**.

**System**, under Administer, shows what this deployment needs to run safely, as a list of
checks. Only your organization's administrators see it. Each check says, in one sentence, what
is so, and what to do about it:

| State | Meaning |
|---|---|
| In order | Nothing to do. |
| Needs attention | Something to look into; the check says what. |
| Not set up | Optional, or still to do: alerts, a registry, an EHR, an agent of your own. |
| Does not apply | Not relevant to how this deployment is set up. |

The checks: sign-in, who runs the deployment, the public address, each person's own address as
the server sees it, patient data mode, the sealing key, the database, the audit trail's last
verification, the daily checkpoint and its signature, the daily jobs, backups, alerts, limits,
the EHR connection, the agent registry, the agents served, and the engine's version.

From the same view, without a terminal:

- **Verify now**: verify the whole audit trail.
- **Send a test alert**, once an alert destination is set.
- **Check the connection** of each EHR registered to launch Mendari.
- **Hold all automation**: every decision goes to a person at once, until the hold is lifted.
  Both ask first, take a reason, and are kept in the audit trail.
- **Erase a decision's kept input**, on a patient's request or for a case recorded by mistake.
- A banner when a version you serve was recalled by its registry.

A fresh install leaves a few steps for you, and "Finish setting up" on the Overview lists
them in order: invite a second administrator (**Access**), set an alert destination
(`MENDARI_ALERT_WEBHOOK`, then send a test alert), name the agent registry if you left it for
later (run `./mendari-site install` again and give its address), and, last, adopt an agent in
the **Agents** view. Until then the bundled demo agent is the only one: it answers from canned
examples and decides nothing real.

**Invite the second administrator before you adopt.** Whoever adds an agent can neither start
serving it nor approve it: someone else does. With one person in your organization, an added
agent stays "not in use yet" ([Adopting an agent](adopting-an-agent.md#one-person-alone)).

## Day to day

```bash
./mendari-site status     # what is running, whether it is ready, the last backup
./mendari-site logs jobs  # what the daily jobs wrote (also: engine, proxy, postgres)
./mendari-site stop       # stop everything; the data stays
./mendari-site start      # start again, or restart after editing .env
```

The daily jobs run a few minutes after the first start, then once a day. A job that fails is
never passed over: it is written in the jobs' log, the `jobs` service shows as unhealthy in
`./mendari-site status` until a run passes, and the System view shows it. If the audit trail
does not verify, the engine also tells your alert destination.

**To change a setting**, edit `.env` and run `./mendari-site start`. The script first checks
the settings as the server will read them, and changes nothing if the server would refuse them.
The bounds on every wait (on the database, the work that calls a model at once, the stop) are
listed with their defaults in `docker-compose.yml`, and set in `.env` like any other: how to
choose each is in [Deploying with real patient data](../deploying-with-phi.md#4-limits-and-quotas).
The drain (`MENDARI_DRAIN_S`) is the one set in `docker-compose.yml` itself, beside the engine's
grace period (`stop_grace_period`), which is ten seconds more: change the two together.

**To renew the certificate**, replace `tls/fullchain.pem` and `tls/privkey.pem`, then run
`./mendari-site stop` and `./mendari-site start`: the front reads them when it starts. The
install's summary says when the current one expires.

## Backups and restore

A backup is made every night into `backups/` and read back before it is kept. One more, now:

```bash
./mendari-site backup
```

Copy `backups/` and a copy of `.env` somewhere off the machine. Both are needed to recover:
the backup holds the data, `.env` holds the keys that open it. `backups/log/` is the signed
log's export, which only grows: a copy of it off the machine is what shows, later, that the
audit trail was not rewritten ([the log's export](../operations/log-export.md)).

Before restoring, check the original registry history. **If the registry has ever
signed a log head, or you cannot establish whether it has, repair forward on the
original database.** This applies to `rollback --restore` too. Even a pre-log
registry `/3` backup can fork a signed `/4` history on the next upgrade. Keep
the original trust evidence and follow the
[incident runbook](../operations/incident-runbook.md#backup-and-restore).

For a supported restore, run

```bash
./mendari-site restore backups/mendari-20261124T020000Z.dump
```

It asks first. Then it restores the backup into a new database, **verifies the restored audit
trail before using it**, puts it in place while keeping the database as it was beside it, holds
all automation, signs everyone out, **erases again what was erased since that backup**, and
starts. It reads those erasures from the database it replaced, and from the
[recovery journal](#a-recovery-journal-on-another-machine) where you keep one. The audit trail names them
`mendari:restore`. No other data is deleted. Before it starts, it says what to do next: what else was done
after that backup (people or keys removed, approvals revoked) must be done again, as the
[incident runbook](../operations/incident-runbook.md) describes. Where the replaced database
could not be read, could not be matched to the backup, or was itself put back from a backup or the
archive, it says so: what was erased then is back, and is yours to erase again. Read that part even
if the start fails: it is not repeated. Lift the hold with `./mendari-site lift <id>` once you know why you restored, and
drop the kept database with `./mendari-site forget <name>` when the incident is closed.

The wrapper needs the original database to check the registry history. A fresh,
empty installation cannot establish the history of a missing registry. Keep the
original installation available when planning a move.

If the command stops, keep both databases, the backup, `.env`, the exact images
and the files in `backups/`. Check `./mendari-site status`. When it reports a
pending restore, wait for the original command and its containers to stop, then run

```sh
./mendari-site restore --resume
```

This also resumes a confirmed rollback, including an interrupted drain or
backup before staging. Once a copy is staged and verified, the pending record
identifies the original and staged databases and the exact backup. The wrapper checks
the actual database after a lost reply. It resumes the first unfinished step,
including reopening the log, placing the automation hold, ending restored
sessions and writing the checkpoint. Ordinary starts stay blocked until those
checks pass. If they disagree with the recorded intent, keep services stopped
and preserve the evidence for recovery. Never delete the pending record to
force a start.

### A continuous archive

The nightly backup can lose a day. If you have a second disk or a mounted share, the site can
also keep a continuous archive of its database there: every change a moment after it is made,
and a whole copy a day. It is off until you name the folder:

```bash
./mendari-site archive on /mnt/second-disk
```

The folder must exist (mount the disk first), be outside this install, and not be writable by
everyone. The archive goes in `mendari-archive/` inside it, readable only by the user who
installed. It is kept for 14 days or 50 GB, whichever is less (`--keep-days N`, `--max-gb N`).
`./mendari-site archive` says how far it is whole and which times it can restore. `archive off`
stops it and leaves the files for you to delete.

- **It holds everything the database holds**: sealed inputs, the audit trail, accounts and
  password hashes. Mendari does not encrypt the folder, so use an encrypted disk.
- **An input you erase stays in the archive** for a time that is not bounded by how long the
  archive is kept. The log and the copies from before the erasure hold it until they are too
  old (the days you keep and about a day). The database also keeps the erased bytes in the
  page that held them until it writes over that page, and every daily copy taken until then
  holds them too. Restoring to a time before the erasure brings the input back, and you must
  erase it again. If you promise erasure within a number of days, the archive cannot keep that
  promise: keep its disk encrypted and its access as narrow as the database's.
- **It does not hold `.env` or `tls/`.** Without the keys in `.env` the archive cannot be
  opened. Keep a copy of both elsewhere.
- **On the same machine it does not survive the machine.** A folder on the same disk is warned
  about. Prefer a share of another machine, or copy the folder off.

Mendari never waits for the archive. If the disk is full, slow or not mounted, the site serves
as before and the `jobs` container says `THE CONTINUOUS ARCHIVE IS NOT WHOLE` every minute, is
shown as unhealthy, and the daily jobs fail. The console's System view does not show the archive
yet. The database keeps up to 4 GB of its log for an archive that has stopped, then goes on
without it. That leaves a gap no time inside can be restored to, which the jobs also report.

### A recovery journal on another machine

Without it, what was erased after a backup is erased again only from the database a restore
replaced. If that database is gone, with the machine say, nothing knows what was erased. A
recovery journal does: the engine records each erasure there **before** it makes it, signed, as
tags that name no patient ([ADR-0042](../decisions/ADR-0042-erasures-survive-a-restore.md)). It is off until
you set it up, and it must be on a **second machine**: one on this machine is lost, or put back,
with the database, so Mendari offers none.

What it costs: from then on **an erasure is refused while that machine does not answer**, and an
engine started, or a backup restored, without it answers nothing but health, sign-in and the System
view. While the machine is away, `./mendari-site status` and the System view say so: put it right
before you restart anything. Enrol only after you have restored one of your backups as a test, on a
test install.

**An enrolment is for good.** No command undoes it, and from then on the database refuses every
erasure to an engine, or a command, that has no `MENDARI_RECOVERY_*` settings. To leave a
custodian, set up another one, set its address in `.env` with the same two keys, stop the engine, and
say that the first is gone: `mendari recovery erasures --db "$DATABASE_URL" --acknowledge no_journal
--by <you>`, run as in step 3. Then make a backup and delete the older ones, as in step 4: the new
journal does not have what the first one had. An older backup, restored, is erased again from what
the new one has, and the command and the end of the restore say that it is from before that journal
was begun. Only if the keys are lost make new ones. A backup from
before that is then refused as `another_deployment`, until you acknowledge that too.

1. On the second machine, make a folder with a certificate for its name, and run the custodian
   with the engine's own image:

   ```bash
   mkdir -p mendari-custodian/journals mendari-custodian/tls && cd mendari-custodian
   openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 730 -subj "/CN=custodian.example" -addext "subjectAltName=DNS:custodian.example" -keyout tls/key.pem -out tls/cert.pem
   umask 077 && printf 'MENDARI_RECOVERY_TOKEN=%s\n' "$(openssl rand -hex 32)" > token.env
   docker run -d --name mendari-custodian --restart unless-stopped --user "$(id -u):$(id -g)" --env-file token.env -p 8443:8443 -v "$PWD/journals:/journals" -v "$PWD/tls:/tls:ro" --health-cmd 'python -c "import ssl, urllib.request as r; r.urlopen(\"https://127.0.0.1:8443/live\", context=ssl._create_unverified_context())"' <the engine's image> mendari recovery custodian --folder /journals --cert /tls/cert.pem --key /tls/key.pem
   ```

   `docker ps` calls it `healthy` once it answers. Without `--health-cmd` it would say
   `unhealthy` for good: the image's own check asks for an engine, which this is not.

2. On the engine's machine, add to `.env` the address, the same token, two new keys and the
   certificate:

   ```bash
   printf 'MENDARI_RECOVERY_CUSTODIAN=https://custodian.example:8443\nMENDARI_RECOVERY_KEY=%s\nMENDARI_RECOVERY_TAG_KEY=%s\n' "$(openssl rand -base64 32)" "$(openssl rand -base64 32)" >> .env
   cat token.env >> .env
   printf 'MENDARI_RECOVERY_CA=%s\n' "$(openssl base64 -A -in cert.pem)" >> .env
   ```

   Keep a copy of the two keys with your copy of `.env`, and never on the second machine: the
   journal cannot be read for a restore without them.

3. Stop every engine on this database, enrol it, and start. One left running with the old settings
   records nothing, so its erasures are refused from then on; start it again with the new ones. Until
   the database is enrolled, an engine with these
   settings answers nothing but health, sign-in and the System view:

   ```bash
   docker compose stop engine jobs
   docker compose run --rm --no-deps -T engine sh -c 'mendari recovery enrol --db "$DATABASE_URL"'
   ./mendari-site start
   ```

4. Make a backup (`./mendari-site backup`), and delete the older ones, with their copies off the
   machine, as soon as you can do without them. What was erased between such a backup and the enrolment is
   in no journal: restored, it is back until you erase it again. The restore says so when the
   backup is one of those.

`restore` and `recover` then ask the journal themselves, before the restored database is served.
`rollback --restore` does not: the older release has no such command. Whoever administers the second
machine can delete the journal, though not change it unseen: a missing or altered one stops the
engine from serving, and is never read as "nothing was erased". `start`, `upgrade`, `rollback`
and `status` say when the engine is up and answers no request because of the journal, and what to
run next.

**One database has the journal at a time.** To recover another copy of the database, as a test or on
another machine, with these settings takes the journal: the engine on the first one then answers
nothing (`erasures_pending`). So test on a copy of the custodian's folder, behind a custodian of its
own. If it happened, stop every engine on both, and run `mendari recovery erasures --apply --db
"$DATABASE_URL"` on the one you keep. It takes the journal back, and erases what was erased on the copy.

**Clocks.** Where several engines share the database, keep their clocks together (NTP): an erasure
has 120 s to be made, by the clock of the engine that makes it, and another engine finishes one it
takes to be older. With clocks further apart than that none is lost, but one can be refused for
nothing, or made by the other engine.

**A slow link.** An engine reads the whole journal before its first answer, about 4 KB for each entry,
in parts of 1 MiB with 30 s for each. Afterwards it reads it again only when it has changed.

**What stands between.** An answer that does not come from the custodian itself, such as a proxy's
error page, counts as no answer. Erasures are refused until the custodian is reached again, and a
running engine goes on.

**A release from before the journal does not keep it** (0.6.0 and earlier). `rollback` to one says
so: what is erased while it runs is recorded nowhere else, and `status` says `NOT KEPT`.
(`NOT IN USE` is another matter: the engine was started before `.env` named the journal. Run
`./mendari-site start`; until then an enrolled database refuses every erasure.) Erase nothing on it that can wait. Once
back, make a backup and delete those made before the last such erasure.

**An older copy of its folder is not always noticed.** Put back, it stops the engine only if the
journal has begun a new generation since the copy was made (a restore does that, and a nearly full
journal). Otherwise what was erased since that copy is in no journal, nothing says so, and a
backup from before those erasures is served with what they erased. So back the folder up after
each day's erasures, apart from the engine's own backups, and put a copy back only if the folder is
lost. Then delete the engine's backups made before its last erasure, or erase again by hand after
restoring one. If the journal is lost for good, the
[incident runbook](../operations/incident-runbook.md#backup-and-restore) says how a person ends it.

Say how old your oldest backup can be (`MENDARI_RECOVERY_HORIZON_DAYS`). With that, a nearly full
journal begins again without the erasures no backup can undo. Without it nothing is ever left out,
and after about 32,000 erasures the next one is refused. An older backup, or a database left longer
ago than that, is still recovered whole: the parts of the journal before are kept in the custodian's
folder. Delete none of them. If one cannot be read, the restore says that it cannot tell.

### Recover from the archive

```bash
./mendari-site recover                            # as it was a moment before
./mendari-site recover --to 2026-12-16T14:03:00Z  # or at this time, in UTC
```

Use it after a mistake, or when the database itself is gone: while the archive is on, no other
command starts an empty database in place of one that is missing. Nothing runs `recover` for you.

If the database is gone and `recover` cannot replay the archive, `./mendari-site archive off
--yes` turns the archive off (its files stay). Then `./mendari-site start` makes an empty
database and `./mendari-site restore` puts your last nightly backup in it, as for a site with no
archive. Everything after that backup is lost.

The archive is of one database. If another database takes its place, or the folder already
holds another site's archive, the archiver stops and the jobs say so: it never writes the other
database into it, since `recover` would then restore that one.

It replays the archive apart from the database in use, then asks. From there it is a restore: it
stops the services, verifies the audit trail of the copy before using it, holds all automation,
signs everyone out and starts. It also changes the database's password, so an engine left
running somewhere with the old settings can no longer open the database. It ends with what was
started and never reported finished, to check against your other systems before anything is sent
again.

Then do again what was done after the time you restored to, as after any restore, and **keep a
new copy of `.env`**, which holds the new password. If the command stops halfway, nothing else
starts. Run `./mendari-site recover --resume`.

Limits:

- Work done between the archive's last moment and the loss is gone, and so is any record that a
  key was revoked, a hold set or an input erased in that time. Mendari cannot list it once the
  database is lost. Check your own records.
- A hold stops automation. It does not stop an action that a person released before the loss and
  that was never started, so pause the systems that run actions until you have reconciled them.
- A deployment whose registry signs is refused, as for a restore.
- The new password stops other engines, not your other systems or someone holding the new `.env`.

## Upgrades

Update the whole `deploy/site` folder together. Keep the previous image available on
the machine. If using a release image, give the check and upgrade the same
`--image <image>@sha256:<digest>`. Run one site operation at a time.

```bash
git pull
./mendari-site upgrade --check
```

The first command after `git pull` checks the database and audit trail only. It can
build or pull the image and start the database server to read it. It makes no
settings, backup or data changes. A site installed with `--no-start` and no database
yet has nothing to check or back up.

### Crossing from 0.5.0 or earlier to 0.5.1 or later

Upgrades from releases before 0.5.1 are no longer tested with those releases. Try yours on a
restored copy first
([what is tested](../operations/upgrades.md)).

**Schedule downtime, even on an engine-only site.** Both 0.5.0 and 0.5.1
write `mendari-engine/5`. An old worker can release a newer worker's retry
reservation without writing an audit event. A registry migration cannot stop
that worker. The check reports the releases inside the images and the need
for a drain, including when you skip releases. The same precautions apply
when going back.

1. Close external admission and pause client retry queues, job advances,
   uploaders and schedules. Drain or terminate every other writer and wait for
   one-off commands to exit. The wrapper controls this Compose project only.
   Keep the queues paused through any interruption and startup checks.
2. Preserve `MENDARI_INPUT_HASH_KEY` and the original request identifiers. List what is
   outstanding with the newer image, read-only. The check prints the exact command:

   ```bash
   MENDARI_IMAGE=<the newer image> docker compose run --rm --no-deps -T engine sh -c 'mendari system outstanding --db "$DATABASE_URL"'
   ```

   Add `--cutover` inside the quoted command, including on the database kept after a
   restore. 0.5.2 is the only release with the command but without `--cutover`: its report
   samples recent events and omits fresh actions and unknown outcomes, so with that reader
   omit the flag and check the complete audit and runner records, even when the report is empty.

   It lists unanswered requests, actions with no receipt, claimed jobs and temporary
   uploads, by id ([upgrades](../operations/upgrades.md#listing-what-is-outstanding)).
   Match unanswered requests and receipts to the audit trail and any external effects.
   A replay of an earlier action is never permission to run it. Obtain a fresh
   authorization for an unresolved action after checking what actually happened.
3. For a lost job advance, check `GET /api/store/jobs/{job_id}`, usage and provider
   records. An expired old claim can conceal paid work. Never automatically
   advance it or send `pay_again`. Get explicit agreement to any repeat charge
   and follow the [job step instructions](api.md#retrying-one-job-step).
4. Check for a committed version or dataset before replacing an unfinished
   multipart upload. Earlier upload IDs cannot accept more parts or complete
   under the new release. Let the temporary bytes expire. If still needed,
   start a fresh upload with new keys. A missing upload cannot establish
   whether completion succeeded. See [upload recovery](api.md#retrying-an-upload-in-parts).

### Applying the upgrade

```bash
./mendari-site upgrade
```

1. If the engine is running, its local image ID must match the installed image.
   The installed and proposed images check the **engine and registry** on the same
   database. For example, 0.5.0 and 0.5.1 share engine mark `/5`, but an existing
   registry must move from `/3` to `/4`. An engine-only site has no registry to migrate.
   The new image verifies the audit trail, and the jobs check for forks.
2. The upgrade adds any settings the new version needs and checks the result.
   If the marks and retry protocol are compatible, the current version continues
   serving during the backup. The new version then takes its place.
3. A migration or retry change stops the front, jobs and engine before the
   backup. The retry change first records the intended switch in
   `backups/.upgrade-pending`. The wrapper checks that writers have exited,
   checks for other database clients and prepared transactions, and reads the
   whole dump back. It records the exact dump and SHA-256, database identity,
   images, release numbers, marks, public log identities and a commitment to
   the input hash key in `backups/.upgrade`. It migrates only the stores that
   need it.
4. The script checks the result against the database itself, records the image in
   `.env`, starts the services and waits for the front to become healthy. For a
   retry change it also verifies the running image ID and engine readiness.
   Before reopening admission or resuming queues, check `./mendari-site status`
   for the expected image and `Readiness: ready`. Check both stores if the
   registry is mounted. Complete the [independent registry checks](../operations/upgrades.md#check-the-signed-registry-from-a-separate-machine)
   when upgrading the registry.

**Keep the backup and its record.** The jobs retain this dump until the next
stopped upgrade backup. Copy it and `backups/.upgrade` off the machine. Keep your
separate copy of `.env` up to date.

### If the upgrade stops

With no pending record, an upgrade that keeps the current version serving can
be run again as it was. If the new image is already recorded in `.env`, the
command starts it. Until then `upgrade --check` and `rollback` refuse and name
`./mendari-site start`, which finishes the switch. A `rollback` that keeps the
database and stops at the same point is finished with `start` too. The rest of this section is for an upgrade that stops the
services.

A lost reply can mean the database committed before the connection failed. If
`./mendari-site status` reports an unfinished upgrade, **keep writers stopped**.
Wait for the original command and its one-off containers to exit. Check
the cause of the interruption, then run these commands in order.

```bash
./mendari-site upgrade --resume --check
./mendari-site upgrade --resume
```

Resume uses `backups/.upgrade-pending`. A `backup=-` entry records the intended
drain without a confirmed dump. A stop request may have failed before any
writer exited. Check for surviving services and keep admission closed.
Resume repeats the stop and takes a fresh offline backup. Keep any unconfirmed
file separate. Never guess from the
newest filename. Once a dump is recorded, resume checks that exact copy. Before
it stops anything, resume checks that every writer has exited and that the
database has no other clients or prepared transactions. A writer still running
is refused: stop it, then resume. A retry cutover, where neither mark changes,
keeps the recorded copy: check for intervening writes before proceeding. So does
an upgrade that changes a mark once a store has been migrated. While both stores
of such an upgrade still hold the marks they had before it, resume never reuses
the copy: a writer that ran and exited since may have written what it lacks.
Resume takes a new stopped backup and records it in place of the first. The
first stays in `backups/` until the daily jobs prune it after
`BACKUP_KEEP_DAYS`: copy it elsewhere to keep it longer. Start nothing by hand,
such as `docker compose up`, while an upgrade runs or is pending: a writer that
starts and exits between the backup and the migration is seen by no check, and
a restore of that backup drops what it wrote.

Resume checks the images, stores, input key and configured log origins, current
and next public keys and registry acceptance key. If writing
`backups/.upgrade` was interrupted before migration, resume can publish it over
the exact prior note or in its original empty location. The previous note is
retained as `backups/.upgrade-prior-<digest>`. The check alone writes nothing.
Resume then finishes any remaining migration and completes the image switch.
If the records, images, log settings or dump cannot be verified, recover the
originals before retrying. Do not delete
the pending record, edit the marks or substitute a rebuild or another backup. If you
cannot establish which database or files belong to the upgrade, keep the services
stopped and follow the [incident runbook](../operations/incident-runbook.md#backup-and-restore).

Once startup has been requested, **assume the new release may have admitted
work**, even if startup reported failure. Keep traffic and queues paused.
Check `./mendari-site status` and `./mendari-site logs engine`. Repair forward
with the recorded new image. When no operation is pending and the checks
agree, `./mendari-site start` starts that image. Never edit `.env` to put the old
reader on the newer database.

#### What each stop leaves, when a mark changes

From 0.5.2 to 0.6.0 the engine's mark rises. Wherever the upgrade stops, the database is whole,
at one mark or the other, and the message names one way on:

| Where it stopped | The database | On the first run | On a resume |
|---|---|---|---|
| The stop of the services was not confirmed | `/5`, some may still run | Check each writer, then run the upgrade again | A resume stops nothing: it refuses a writer still running, and names it |
| The audit trail does not verify after the stop | `/5`, services stopped | Keep them stopped and follow the [incident runbook](../operations/incident-runbook.md). Once it verifies, `./mendari-site start` | The same, but still pending: once it verifies, `upgrade --resume` |
| The check or the backup failed | `/5` | The previous version was started again. If its marks could not be read, nothing was started: the message says so | Nothing was started: everything stays stopped and pending. Repair the cause, then `upgrade --resume` |
| The backup's record was not confirmed | `/5`, services stopped | `./mendari-site status`, then `upgrade --resume` if an upgrade is pending | `upgrade --resume` |
| A client was connected after the backup, before the migration | `/5`, pending | Stop it, then `upgrade --resume`, which takes a new backup | The same |
| The migration failed, or its reply was lost | `/5` or `/6`, pending | `upgrade --resume` reads which. At `/5` it takes a new backup | The same |
| A client was connected after the migration | `/6`, pending | Stop it, then `upgrade --resume`, which keeps the backup | Stop it, then `upgrade --resume`, which keeps the backup |
| The image or the end was not confirmed | `/6`, pending | `upgrade --resume` | The same |
| The new version did not start | `/6`, nothing pending | Repair the cause, then `./mendari-site start` | The same |

### Going back

```bash
./mendari-site rollback
```

When both store marks and the retry protocol are compatible, the previous
version starts on the same database and keeps subsequent work. Returning to a
newer retry protocol or advancing a mark follows the upgrade procedure.

**Returning to 0.5.0 or earlier from 0.5.1 or later requires the original
stopped backup, even with no registry.** An older reader can misinterpret or
reject newer replay records. A plain rollback and an upgrade aimed at the old
image both refuse that switch. Prefer forward repair. If a restore is necessary,
pause admission and queues and follow the [cutover precautions](#crossing-from-050-or-earlier-to-051-or-later)
first.

**Going back with a restore loses work since the backup, and brings back what was erased since.**
The older image cannot erase it again by itself, as `restore` does. An input or a note erased after
the backup is in the restored database until you erase it again, and stays in the backup file. Read [what a restore brings back](../operations/upgrades.md#what-a-restore-brings-back)
before you choose. A restore is unavailable
for a signed registry or uncertain signing history. Only the dump named
by the upgrade, with its original checksum, can be used. Keep the exact two images.
A missing record or an older record containing only a filename and image names
cannot establish this match. Preserve the current database and consult the
[incident runbook](../operations/incident-runbook.md#backup-and-restore) in that case.

```bash
./mendari-site rollback --restore backups/<the backup the upgrade made>
```

The command asks for confirmation. Across the retry change, it records the
rollback in `backups/.restore-pending`, drains the newer writers and records a
separate verified backup of their database before staging the original dump.
Copy both dumps and the restore receipt off the machine. Only the pre-upgrade
dump goes to the older image. The separate `-after-0.5.0.dump` copy is for
recovery with the newer image and follows ordinary backup retention. Preserve
its name and the restore receipt. The wrapper also checks the receipt's
checksum to recognize a renamed copy. Keep all newer backups away from
older readers, including any off-site copy whose provenance the wrapper
cannot establish.

If the registry signs during the drain, the rollback stops. Run
`./mendari-site restore --resume` once the command and its containers have
exited. If it can verify the signed original and confirm the restore never
reached the swap, it archives the declined intent and returns a failure
without starting anything. Preserve that database and repair forward on the
newer image. Unknown history or conflicting evidence keeps the operation
blocked.

The command restores the original dump into a separate database.
The previous image checks both stores and verifies the audit trail there before the
image setting or the live database changes. The prior database stays alongside the
restored one. Automation is held, everyone is signed out and a checkpoint is made
before serving. Keep external admission and queues paused. An interrupted
retry rollback never restarts services on its own. Verify that every writer
exited. If the swap is uncertain, keep everything stopped and check which
database is in use.
If a restore is pending, finish it with `./mendari-site restore --resume` as above.

Before reopening, reconcile post-backup holds, revocations, erasures, actions,
receipts and requests with the database the restore kept (`mendari_before_<time>`).
Across a retry change, the rollback also prints the `mendari system outstanding`
command that lists that database's unanswered requests, receipts, jobs and uploads.
Reapply required protections. Check job usage and upload outcomes separately.
Never blindly repeat operations whose keys or effects may be missing from the
restored database. Follow the [incident runbook](../operations/incident-runbook.md#backup-and-restore).
The rollback prints commands to read the kept database with the newer image.
Use the time in the backup's name for `--since`.

```bash
MENDARI_IMAGE=<the newer image> docker compose run --rm --no-deps -T engine sh -c 'mendari audit export --administrative --since 20261124T020000Z --db "postgresql://mendari:$POSTGRES_PASSWORD@postgres:5432/mendari_before_20261124093000"'
```

[Upgrades and going back](../operations/upgrades.md) says what a mark is, and what an engine
says when it meets one it cannot write to.

## In an emergency

```bash
./mendari-site hold "investigating a missed emergency"   # every decision goes to a person
./mendari-site holds                                     # the holds in force
./mendari-site lift <id>                                 # lift one
./mendari-site verify                                    # verify the whole audit trail
```

`hold` is written straight to the database, so it works with the engine down (the database
server is started if it is not running). If `verify` fails, hold all automation, keep the
database as it is, and follow the [incident runbook](../operations/incident-runbook.md).

## The settings in `.env`

The installer writes these. Change one by editing `.env` and running `./mendari-site start`;
[Deploying Mendari with real patient data](../deploying-with-phi.md) explains each of Mendari's
own settings in full, and many more.

| Setting | What it is |
|---|---|
| `MENDARI_IMAGE`, `MENDARI_IMAGE_PREVIOUS` | The engine's image in use, and the one before it (`upgrade` and `rollback` change them). |
| `MENDARI_PUBLIC_URL`, `SITE_HOST` | The address people open, and its name. |
| `SITE_HTTPS_PORT`, `SITE_HTTP_PORT` | The ports the machine listens on (443 and 80). |
| `SITE_UID`, `SITE_GID` | Who owns the files in `backups/`: whoever installed. |
| `MENDARI_OIDC_ISSUER`, `MENDARI_OIDC_CLIENT_ID`, `MENDARI_OIDC_CLIENT_SECRET` | Sign-in with your identity provider. |
| `MENDARI_ACCOUNTS` | `memberships`: people and their roles are managed in the console. |
| `MENDARI_OPERATOR_ORG` | The organization whose administrators run this deployment: they see the System view and may verify the whole audit trail. Yours (`default`). |
| `MENDARI_BOOTSTRAP_ADMIN`, `MENDARI_BOOTSTRAP_ORG_NAME` | The first administrator's sign-in address, used once, and what your organization is called. |
| `MENDARI_PHI_MODE`, `MENDARI_PHI_KEY`, `MENDARI_INPUT_HASH_KEY`, `MENDARI_RETENTION_DAYS` | Patient data mode (`encrypt` or `hash`), its two keys, and after how many days kept inputs are deleted. |
| `POSTGRES_PASSWORD` | The database's password. |
| `MENDARI_CHECKPOINT_KEY` | Signs the audit trail's daily checkpoint. |
| `MENDARI_RELEASE_KEY` | Signs the token an answer that releases an action carries, for the system that runs it to check (`/.well-known/mendari-release-keys`). `mendari release-key rotate` prints how to change it: `MENDARI_RELEASE_NEXT_KEY` first, then the new key with `MENDARI_RELEASE_PREVIOUS_KEYS` (lines you add to `.env`), with `MENDARI_PUBLIC_URL` as the server has it. `MENDARI_RELEASE_TTL_S` shortens a token's life (60 seconds at most). |
| `MENDARI_LOG_KEY` | Signs the heads of the log over the audit trail ([ADR-0039](../decisions/ADR-0039-the-log.md)), which make each decision's receipt. Made by `mendari-site install`, also for a site installed before it; its first key is kept in the database with the first head, so a lost line signs nothing until it is put back. `mendari log rotate-key` changes it: `MENDARI_LOG_NEXT_KEY` first, on every instance, then the command, then the new key ([the runbook](../operations/incident-runbook.md)). `MENDARI_LOG_BATCH_MS` sets how often a batch is signed, `MENDARI_LOG_LAG_ALERT_S` how far behind it may fall before an alert, and `MENDARI_LOG_ORIGIN` the log's name. The installer writes the name with the key (`mendari-site upgrade` adds both to a site installed before them, before the new version migrates, and draws the name anew whenever that migration opens the log), and an engine signs only the log this name names, and does not start with the key and without the name; a restore opens a log of a new name and writes it here, or, where the restored database holds no log, takes the name out. |
| `CRON_SECRET` | What the daily jobs show the engine. It is of no use from outside: the front refuses their routes. |
| `MENDARI_REGISTRY_LOG_ORIGIN`, `MENDARI_REGISTRY_LOG_KEY`, `MENDARI_REGISTRY_LOG_NEXT_KEY`, `MENDARI_REGISTRY_SIGNING_KEY` | A mounted registry's permanent name, log signer, planned rotation and acceptance signer. The upgrade check compares public identities. Keep the original settings through a resume. See [registry signing](../operations/registry.md#checking-a-version-against-the-signed-log). |
| `BACKUP_KEEP_DAYS` | Days to keep ordinary backups in `backups/`. The last stopped upgrade backup stays until the next such upgrade. |
| `MENDARI_ALERT_WEBHOOK`, `MENDARI_ALERT_SECRET` | Where alerts go (empty until you set it; treat it as a secret), and the secret that signs them. |
| `MENDARI_TIMEZONE` | Calendar days and displayed times. |
| `MENDARI_RATE_LIMITS` | Limits on costly calls and on sign-in (`on`). |
| `MENDARI_ENVIRONMENT` | What this deployment is called in its own records (`production`). |
| `MENDARI_PROVIDER_ALLOWED_ORIGINS`, `MENDARI_FHIR_ALLOWED_SERVERS` | The only services Mendari may call and the only FHIR servers it may read, as comma-separated origins. A lone comma means none. An administrator can allow one agent's service at a public address from the console; a service on your own network, and every FHIR server, is added here. |
| `MENDARI_REGISTRY_URL`, `MENDARI_REGISTRY_COUNTERSIGNATURE` | The agent registry you adopt agents from (empty until you give it: `./mendari-site install` asks), and that it must have counter-signed what it lists. |
| `MENDARI_AGENT_STORE` | `on`: your organization keeps the versions of agents it adds from the registry, in the database. |
| `MENDARI_CACHE_DIR`, `MENDARI_CONFIG_DIR` | Where the engine keeps what it pulls from a registry: a Docker volume, kept across upgrades. |

A few more may be added at the end of `.env` if the machine needs them. They are read by the
template, not by Mendari:

| Setting | What it is |
|---|---|
| `SITE_ARCHIVE_DIR`, `SITE_ARCHIVE_ID`, `SITE_ARCHIVE_KEEP_DAYS`, `SITE_ARCHIVE_MAX_GB` | [The continuous archive](#a-continuous-archive). Written by `./mendari-site archive on`, never by hand. |
| `SITE_ARCHIVE_MEMORY` | The archiver's memory limit (256m). |
| `SITE_ENGINE_MEMORY`, `SITE_POSTGRES_MEMORY`, `SITE_PROXY_MEMORY`, `SITE_JOBS_MEMORY` | Each service's memory limit (1g, 1g, 128m and 256m). |
| `SITE_ENGINE_STOP_GRACE` | How long the engine is given to stop (`40s`): its drain, `MENDARI_DRAIN_S` (30 s unless set in `.env`), and ten seconds more. Set the two together: an agent whose call may take longer than 30 s needs a longer drain, which the engine says when it starts. |
| `SITE_SUBNET`, `SITE_PROXY_ADDRESS` | The private network the services share (`172.31.87.0/24`) and the front's address in it, the only one the engine trusts to say where a request came from. Change both if that range is taken on your machine. |

## Removing it

```bash
./mendari-site stop
docker compose down --volumes   # in this folder: this deletes the database
```

Keep `backups/` and `.env` if the audit trail must be kept.

## The other ways to run, and the rest

This page covers one machine. The same engine also runs:

- on **Kubernetes**: [`deploy/kubernetes/`](https://github.com/mendari-hq/mendari/tree/main/deploy/kubernetes);
- on **one server where you bring the proxy, the certificate and the backups**:
  [`deploy/onprem/`](https://github.com/mendari-hq/mendari/tree/main/deploy/onprem);
- on **Vercel**, as the project's own hosted site does:
  [`deploy/vercel/`](https://github.com/mendari-hq/mendari/tree/main/deploy/vercel);
- on **a developer's machine**, with synthetic data: `docker compose up --build` at the
  repository's root.

[Deploying Mendari with real patient data](../deploying-with-phi.md) is the long reference: every
setting, sign-in and roles in detail, limits and quotas, what leaves your network, logs, and
the checks to run before go-live. [Connecting an EHR](connecting-an-ehr.md) covers the launch
from your EHR, and the [incident runbook](../operations/incident-runbook.md) what to do when
something goes wrong.
