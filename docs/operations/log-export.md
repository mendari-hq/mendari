# The log's export

The engine signs a log over its audit trail ([ADR-0039](../decisions/ADR-0039-the-log.md)): each
event a leaf of a Merkle tree, and a signed head over the tree at every batch. A head is only as
good as the places it is kept outside the database. At a one-machine install
([Install at your site](../guides/install-at-your-site.md)) that place is `backups/log/`, which
the jobs container writes and the engine cannot.

## What the folder holds

| File | What it is |
|---|---|
| `heads.jsonl` | Every head exported, oldest first, one `{"note": "..."}` a line. Only ever appended to. |
| `checkpoint` | The newest exported head (the last line's note). |
| `log-keys.json` | The log's keys: its first key and every key introduced since (`mendari.log-keys/1`). It only grows. |
| `tile/<L>/...` | The tree's hashes, 256 a tile (C2SP tiles). A full tile, or a partial one of a given width, never changes. |
| `tile/entries/...` | Every leaf's entry: ids, hashes and times, never an event's payload. |

The format is the specification's ([`docs/spec/log.md`](../spec/log.md), section 8.2).

## How it is written

Every minute, and in the daily run, `jobs.sh log` sends the engine the last line of
`heads.jsonl` and `log-keys.json` (`POST /api/internal/log/export`, the jobs' secret). The
engine reads its newest head, its keys, and the tiles and entries behind the head in one read of
the database, and checks, before anything is written:

- that the database's log is the one the engine is configured with (`MENDARI_LOG_ORIGIN`, which
  is outside the database);
- that the head verifies by the log's keys, and that those keys extend the ones exported;
- that the head extends the last one exported, by a consistency proof from the tree;
- that the tree gives the head's root, and every entry sent hashes to its place in the tree.

It answers with what the folder lacks. The jobs write the tiles and entries and `log-keys.json`,
then the head's line, then `checkpoint`, each part on the disk (`sync`) before the next; a file
that is there with other bytes is refused, and nothing is written. A head is appended when the log grew, and once a day when only
its time moved (a heartbeat). Each head appended is a line of the jobs' output:

```text
2026-12-11T02:00:00Z log: appended mendari.example.org/mendari/log 1840213 3Jq...= 1796536800000
```

That is the log's name, its size, its root and the head's time in milliseconds.

The command line writes the same folder from a database you name, for a deployment without
the jobs container: `mendari log export --dir <folder> --db <database>`.

## When it is refused

`THE LOG'S EXPORT WAS REFUSED (<code>)` on the jobs' output, a critical alert (`log_export`) once
an episode, and the jobs container unhealthy until an export passes: the engine's newest head is
not one history with the last head exported. `fork`: another history at a size the folder holds.
`rolled_back`: the database is behind the folder. `tiles`: a row of the database, or a file of the
folder, does not hold. `origin`: the database's log is not the one the engine is configured with
(`MENDARI_LOG_ORIGIN`): a reopen's new name not yet set on every instance (`mendari log reopen`
changes the database and prints the name to set, which `mendari-site restore` records in `.env`
in a step of its own: compare `SELECT value FROM settings WHERE name = 'log.origin'` with the name
the reopen printed), or else a change of the database alone. Follow the
[incident runbook](incident-runbook.md): keep the database and the folder as they are. From then
on the engine signs nothing that does not extend the head the jobs sent (`log.untrusted`),
restarted or not.

After a restore from a backup the log has a new name (`mendari log reopen`, which
`mendari-site restore` runs, then records the name it printed as `MENDARI_LOG_ORIGIN`). The
engine, configured with that name, says the folder holds another log's export, and the jobs keep
it beside, as `backups/log-before-<time>`, begin a new one, and say so on their error output. Keep
both.

What a crash, a power cut or a full disk can leave is said as such, never as a refused export:
`heads.jsonl ends in a torn line` (an append cut in its middle) and `... is cut short` (a file
renamed in and lost before it reached the disk). The jobs repair neither: the
[incident runbook](incident-runbook.md) says how, once a copy of the folder is taken.

## Checking it

Anyone given the folder and the log's root trust entry checks every head, tile and entry with no
database, on any machine:

```bash
mendari log head --entry --db "$DATABASE_URL" > entry.json   # once, from the site
mendari log verify --dir backups/log --entry entry.json
# valid: 1,840,213 leaves, 412 heads, 3 organizations' streams
```

`mendari log verify` reads the folder with `mendari.log_format` alone. The project's second
verifier, written apart in TypeScript (`verifiers/log/`), checks the same folder:
`node dist/src/cli.js verify-dir backups/log --entry entry.json`. Use a stable copy of the folder.
The Python command streams entries and rereads heads and tiles to check that they have
not changed. It keeps the unfinished tree path, stream positions and recalled versions.
On one synthetic stream, peak memory was 57 MB for 300,001 leaves and 59 MB for
1,000,001 leaves. Median times were 2.44 and 8.30 seconds on an Apple M2 Pro. Allow
more memory for many distinct streams or recalls. The TypeScript verifier streams the folder too:
93 to 100 MiB for 1,000,000 leaves and 193 to 220 MiB for 10,000,000, the larger figures with 20
leaves a stream (Node 24, the same model of machine, beside other work).
See [what it keeps](https://github.com/mendari-hq/mendari/blob/main/verifiers/log/README.md#memory-and-time).

A client of the API
(`mendari.client`, [Using the API](../guides/api.md)) given the folder's address checks that the
heads it was served are the ones exported.

## Following a log from outside

A head says nothing of what the engine showed someone else. Whoever keeps the heads they were served,
and compares them with the export, finds a second history, a rollback or an export that stopped.
`follow`, a command of the second verifier (`verifiers/log/`), does that from files alone, with no
code of the engine's, and measures the longest time a head it was served went without an export that
covers it.

Run it on a machine the deployment's administrators do not control. It needs Node 24, `curl`, `jq`,
the verifier built (`npm ci`, then `npm run build`), the log's root trust entry received through
another channel than the engine, and an API key that may read the audit trail. In a folder of its own,
put the entry in `entry.json` and the line `Authorization: Bearer <key>` in `header.txt`, readable by
you alone. Then, every few minutes:

```bash
#!/bin/sh
# ENGINE: the engine's address; EXPORT: the published export's, which is not the engine's.
set -eu
ENGINE=https://mendari.example.org
EXPORT=https://log.example.net/a-deployment
FOLLOW="node /srv/verifiers/log/dist/src/cli.js follow --entry entry.json --state state.json"
cd /srv/mendari-follow
engine() { curl -fsS --max-time 30 -H @header.txt "$ENGINE/api/log/$1"; }
# The size a note says, or 0 where it says none: nothing else goes into a test or an address.
size_in() {
    found=$(LC_ALL=C sed -n '2{/^[1-9][0-9]\{0,17\}$/p;}' "$1")
    echo "${found:-0}"
}
# The proof between two sizes, the smaller first. One the engine does not give proves nothing.
proof() {
    if [ "$1" -eq 0 ] || [ "$2" -eq 0 ]; then echo '{"proof": []}'; return; fi # no head, or no size
    if [ "$1" -lt "$2" ]; then pair="from=$1&to=$2"; else pair="from=$2&to=$1"; fi
    engine "proof/consistency?$pair" || echo '{"proof": []}'
}
rm -rf new
mkdir -p new/export
KEPT=$(cat kept.txt 2>/dev/null || echo 0)
set --
# An engine that serves no head, or something that is none, does not put off the export's check.
if engine head > new/head.json && engine keys > new/keys.json; then
    jq -rj .note new/head.json > new/head || : # what is no note is for `follow` to refuse
    HEAD=$(size_in new/head)
    proof "$KEPT" "$HEAD" > new/proof
    set -- --head new/head --proof new/proof --log-keys new/keys.json
    if [ "$HEAD" -gt "$KEPT" ]; then KEPT=$HEAD; fi
fi
# The export, never through the engine: the checkpoint first, then the keys that cover it.
curl -fsS --max-time 30 "$EXPORT/checkpoint" > new/export/checkpoint
curl -fsS --max-time 30 "$EXPORT/log-keys.json" > new/export/log-keys.json
EXPORTED=$(size_in new/export/checkpoint)
proof "$KEPT" "$EXPORTED" > new/export-proof
code=0
$FOLLOW "$@" --export new/export --export-proof new/export-proof > new/said || code=$?
cat new/said
size=$(sed -n 's/^kept: \([0-9][0-9]*\)$/\1/p' new/said)
if [ -n "$size" ]; then echo "$size" > kept.txt; fi
exit "$code"
```

At a one-machine install, whose export is a folder, copy the two files from `backups/log/` in the same
order instead of the two `curl` lines.

Exit 0 is `valid`. Exit 20 is a refusal with its code: on `fork`, `rolled_back` or `stale_export`
keep a copy of `state.json` and follow the [incident runbook](incident-runbook.md). A `consistency`
can also be a proof the engine did not give: it holds only if the next runs say it too. Any other exit
is no verdict, and a follower that gives none for an hour needs a person as much as a refusal does.

```text
valid
kept: 1840213
longest uncovered: 1912044 at size 1795520
uncovered now: 61007 at size 1840213
```

The last two lines are milliseconds by the follower's clock, from the run that accepted a head to the
run that found it covered, or to now. They are as fine as the time between two runs. The
[verifier's README](https://github.com/mendari-hq/mendari/blob/main/verifiers/log/README.md#following-a-log)
says what is measured and what the state holds.

### With both verifiers at once

`scripts/check_engine_log.py`, in the repository, does the same with the two verifiers that share no
code, and keeps every head it was served. It needs the repository (`uv sync`), Node 24 with the verifier
built as above, and macOS or Linux. The API key comes from the environment and from nowhere else. It is
not printed, not saved, and not sent to the export's address.

Make the key with the `viewer` role. **No credential reads only the log yet:** this one also reads its
organization's audit trail, so keep it as you would any reader's, and revoke it when you stop. In a
shell that does not record what you type:

```bash
read -rs MENDARI_LOG_READER_KEY && export MENDARI_LOG_READER_KEY
uv run python scripts/check_engine_log.py follow --engine https://mendari.example.org \
  --entry entry.json --folder followed --export https://log.example.net/a-deployment
```

Run it on a schedule. Leave `--export` out where there is no published export, or give it the folder the
export was copied to. The export's address must be on another host than the engine's. The script compares
the names: two names for one machine look like two hosts. `--receipt <decision id>` also checks that
decision's receipt. `followed/` holds each verifier's state and `evidence.jsonl`: every new head, as it was
served, with this machine's time. Copy that file somewhere the operator cannot write.

A head is saved before the engine is asked for its keys or proof. If the engine then drops the
connection, the run gives no verdict on that head, still checks the export, and the next runs ask about the
head again, 16 at a time. An engine that answers without a proof that holds is refused.

Keep the whole folder. If both verifiers' states are lost and the evidence is still there, `follow` stops:
it would otherwise trust the next head it is served, whatever came before. Put the states back, or keep the
old folder and follow in a new one.

| Exit | Meaning |
|---|---|
| 0 | Both verifiers accept what was served |
| 2 | No verdict: an address, a file, the disk or the credential failed, a saved head was never shown to extend the others, or nothing is covered |
| 20 | Refused by both, with the specification's code |
| 21 | The two verifiers disagree: one of them, or the specification, is wrong |
| 22 | Late: the newest head is older than `--max-age` (two hours), or a gap is over `--at-most` |

A log cut short gives `consistency`, since the engine can prove nothing up to a head it no longer has. The
script then says that the engine serves a smaller head than it did.

### The longest time nothing outside covered the log

`coverage` opens no connection. Anyone can run it on saved heads, and on a copy of the whole export:

```bash
uv run python scripts/check_engine_log.py coverage --entry entry.json \
  --evidence followed/evidence.jsonl --export export-copy --listing listing.json --at-most store=3600
```

It measures up to three timelines, each by one clock that is not the operator's:

- `outside`: every head the follower saved, by the follower's clock;
- `archive`: the checkpoints it read from the export, by the same clock;
- `store`: the heads of the whole export, each at the time the store's own listing gives
  (`aws s3api list-object-versions --bucket <bucket> --prefix <prefix> --output json > listing.json`,
  run with the archive custodian's read access, not the operator's). A head counts as stored only where the
  listing gives its name with the `Size` and `ETag` of its bytes. The ETag is compared as an MD5, which
  it is for objects put whole under S3's own encryption (`AES256`), as the hosted archive's are. Under a KMS
  key it is not, and no head counts.

A gap runs from the time a head was signed (or arrived, where that is sooner) to the arrival of the next
newer one. Until then, what was chained after the first head was in the operator's hands alone. The last
gap runs to now, or to `--until`. `--export` takes a whole export here, not its checkpoint alone, as
regular files: a copy that holds links gives no verdict.

`coverage` refuses what `follow` refused: a saved head with no proof that holds, as after a log is cut
short, exits 20. It exits 2 for a saved head that nothing ever came with, or whose proof is from a head
that is not the newest saved before it. Run `follow` again for the first. The second comes from a follower that lost its
state, or from evidence with lines missing. Neither kind covers anything.

The report prints what it assumes, and a result is worth no more than that:

- The outside clock is right. A follower's clock that went back gives no verdict.
- The listing is the store's own, made by someone the operator does not control. The script opens no
  object in the store.
- The start of a gap is a time the operator signed. A signer's clock that ran behind makes a gap look
  longer. One that ran ahead hides at most as much as it was ahead, and the figure from arrival to arrival
  is printed beside it.
- An event is in the first head signed after it. One the operator held back from its log
  is seen only by whoever holds its pending receipt.
- A gap is as fine as the time between two runs.

**No deployment has been followed either way yet.** Both are tested on synthetic logs, the script against
a real engine process on one machine. Until a run against a deployment and its own archive is made and
recorded, its longest gap to external coverage is not known, and this page claims none.

## Hosted archive on S3

The hosted engine can export to a dedicated, versioned S3 bucket in a separate
account. The application database stays on Neon. This feature is opt-in.
Local tests use synthetic data and a simulated S3 service. No account, role,
retention lock, distribution or recovery objective is implied by installing it.

**Get approval for the storage cost and irreversible retention before enabling
this job.** The first successful request can create versions locked for six
years. Have a separate custodian set up a fresh prefix, the bucket policy, the
two federation roles and the read-only distribution. The [policy templates and
acceptance procedure](https://github.com/mendari-hq/mendari/tree/main/deploy/archive)
describe the account separation and access tests. Never reuse a prefix after
reopening a log or copying the database to another deployment.

### The account, and a bucket for backups

**Never open the archive's account on the AWS Free plan.** That plan
[ends](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier-plans.html)
after six months or when its credits run out. The account then closes, and AWS
deletes what it holds 90 days later. A COMPLIANCE lock does not prevent that.
Choose the Paid plan, and keep the payment method valid.

Mendari writes no database backup to S3. If you keep yours there, use another
bucket, and preferably another account, with a 30-day lock of its own. The
archive's bucket has no lifecycle rule and needs none: the writer's policy
refuses one, and nothing in it expires.

**A lock that ends deletes nothing.** A bucket of 30-day backups also needs a
lifecycle rule, or every daily copy stays and is billed for good. The bucket is
versioned, so the rule has two steps: the first hides the current version behind
a delete marker, the second deletes the hidden version. A last rule removes the
markers and the parts of uploads that never finished.

```json
{
  "Rules": [
    {
      "ID": "backups-after-their-lock",
      "Status": "Enabled",
      "Filter": {"Prefix": ""},
      "Expiration": {"Days": 30},
      "NoncurrentVersionExpiration": {"NoncurrentDays": 1}
    },
    {
      "ID": "what-is-left-behind",
      "Status": "Enabled",
      "Filter": {"Prefix": ""},
      "Expiration": {"ExpiredObjectDeleteMarker": true},
      "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 7}
    }
  ]
}
```

S3 [does not delete a locked version](https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-lock-managing.html)
for a lifecycle rule, so a rule that is too short frees nothing early. Expect
about 32 daily copies. This rule has been tried on no bucket: after 35 days, list
the versions (`aws s3api list-object-versions`) and check that the oldest are gone.

### Production configuration

Configure `MENDARI_LOG_KEY`, `MENDARI_LOG_ORIGIN` and `CRON_SECRET` first.
Keep all archive settings in the production environment alone. An incomplete
configuration fails startup so the deployment cannot silently sign without
its independent history. Leave all of these settings absent on a host that
does not participate.

| Setting | Required value |
|---|---|
| `MENDARI_LOG_EXPORT_URL` | Public HTTPS distribution URL ending in the exact bucket prefix, without credentials, query or fragment. Use the same URL as the client's `LogTrust.export`. |
| `MENDARI_LOG_ARCHIVE_BUCKET` | Name of the general-purpose bucket with versioning and a default COMPLIANCE lock of at least six calendar years. |
| `MENDARI_LOG_ARCHIVE_REGION` | Regional endpoint's AWS region. |
| `MENDARI_LOG_ARCHIVE_ACCOUNT` | Twelve-digit account ID of the independent bucket owner. |
| `MENDARI_LOG_ARCHIVE_PREFIX` | A new private deployment path. It contains no organization identifier. |
| `MENDARI_LOG_ARCHIVE_ROLE_ARN` | Dedicated writer in a different account from the owner. |
| `MENDARI_LOG_ARCHIVE_INSPECTOR_ROLE_ARN` | Optional read-only inspector in the bucket account. The default role name is `mendari-archive-inspector`. |
| `MENDARI_LOG_ARCHIVE_ROOT` | Exact verifier key text of the first engine signing key. Verify this public value through a separate trusted channel before the first export. |
| `MENDARI_LOG_ARCHIVE_MAPPING_KEY` | Separate secret of 32 random bytes in base64. Back it up under independent custody. It authenticates progress and protects the organization mapping. Keep it across signing-key rotations. |

The registry has its own history and signing keys. The hosted archive described
here covers the engine's log. It contains entries and cryptographic evidence.
It cannot restore a database, the original cases or the state of an external
operation.

### What a run proves

The authenticated half-hourly job exchanges the production request's fresh
Vercel OIDC token for two short sessions. The inspector checks bucket defaults
and versioning. The writer checks the owner and each protected object. There is
no fallback to a developer token or an ambient AWS profile. Normal decisions
do not contact storage. The integration stops signing if it cannot authenticate
the outside root and the prepared or committed head, including during rotation.

Each run checks the next committed heads in size and time order. A private
create-only preparation binds a single successor to its predecessor. Data and
page receipts precede the public head. The key document advances before a head
that needs it. The versioned checkpoint advances last. Concurrent writers must
agree on immutable bytes and replace only a version whose ETag they checked.
A restart verifies the checksums, versions and tenant mappings of completed
pages before advancing. Partial pages, same-size heartbeats and a rotated key
can all occur in one recovery.

A run starts from the newest head this deployment verified, which it keeps
in its own database, sealed under the mapping key. It checks any head after
that one, reads the partial tiles at the checkpoint's right edge, and
compares the root they give with the signed one. It then proves that the
next head extends it, and reads back what it wrote before the head is
public. Its requests do not grow with the history.

The scheduled job reserves five of its 240 seconds to record status. It
publishes existing signatures first. A deadline can end the run before
the local organization binding cache is refreshed. The next job reads
the confirmed checkpoint again. If the cache remains behind, compare
the signed and archived positions and the job history.

### The full check

A short run does not read what lies below the checkpoint, so the job also
reads the whole archive again, a slice at the end of each run. A full check
begins seven days after the last one began. Each run reads about 2,048
objects of it, with the time publication left, and the next run resumes where
it stopped. At 48 runs a day that is about 98,000 objects a day. The archive
needs 4 to 8 reads for each head it holds: less than a day's work after six
months of one head a run, and 4 to 9 days' after six years.

| Fault | Found |
|---|---|
| A wrong mapping key, root or identity | By the next run |
| An older or missing checkpoint or key document, a head after the checkpoint, a newest head lost or changed | By the next run |
| A tile at the right edge lost or changed | By the next run |
| A torn upload, or any page of the head being published | Before that head is public |
| A new head that does not extend the checkpoint | Before that head is public |
| The whole archive put back to an earlier state | By the next run, while the database keeps its row |
| A full tile or bundle lost (in a locked bucket, hidden by a delete marker), changed, without its lock, or replaced under another version | By the full check |
| Another organization's bundle or binding, the operator's bundles | By the full check, or when that stream next grows |
| An earlier head or preparation lost, added or changed | By the full check |

A fault the full check finds fails the job (`log.untrusted`), and nothing is
signed or published until a check from the first head has passed. Until it is
found, new heads can have been published above it. They are valid heads. The
fault is in the history below them.

Where S3 gives the full check no usable answer (an outage, a refused access, a
listing that makes no sense), nobody can say whether there is a fault. The job
fails with `log.failed`, and the next run reads that place again before it signs
or publishes anything. Once S3 answers, the check goes on from there. If it keeps
failing, every run fails and no head is added: look at the bucket and its
policies first.

Two runs can overlap. A run that finds that another has just published signs
nothing, raises no alert and answers `"more": true`. The next run signs.

The job's answer gives the last complete check under `archive.full_check`: the
leaves it covered (`size`) and the seconds since it began (`age_s`), or `null`
where none has finished. **Signed log** in the operator's checks says the same,
and asks for attention when none has finished or the last one began more than
30 days ago. It then does not keep up: look for runs that end at their
deadline, and measure how long one read takes.

**The first run on an archive that already holds heads**, a run after the row
was lost (a database restored from before it, a changed destination), and a
run after a fault all check from the first head, with the whole time of the
run. The job signs nothing until that check reaches the checkpoint.
`mendari log rotate-key` does not wait for it, so rotate a key only after a run
that answers `"more": false` under `archive`. The check took 4 to 8 reads a
head in the trials. At 15 ms a read, which nobody has measured on S3, that is one or
two runs after three months of one head a run, and 12 to 15 hours of runs
after six years. Plan a restore with that in mind.

`rolled_back` from a run whose database is intact means the archive is older
than what this deployment already verified. Preserve every version and follow
the [incident runbook](incident-runbook.md). Never delete the row
(`log.archive.<digest>.checks` in `settings`) to make it pass: it is the only
record outside the archive that says so. Do not put an older row back either. A
database restored from before a fault was found has forgotten it, and the job
publishes above the fault until the full check comes to it again.

If the archive is missing several final page receipts, the writer checks
that all remaining pages can be reconstructed under the current limits
before saving a replacement. An incompatible page division stops recovery.
Keep the original files. Start with the page and stream limits that
produced the archive. Once a repair writes a receipt, keep the same
limits through completion, including when resuming after an interruption.
A different split can need an intermediate bundle that was never stored.

The **Signed log** check reports both signing and independent coverage. A
partial run is unfinished. A missed hour or failed archive requires investigation.
On a storage failure preserve the root, every version, the signed notes and
the independent client state. Restore access and let the next job resume.
Never erase a preparation, roll back a key document, or replace a binding to
make the check pass. A successful local test supplies no measurement of the
longest production gap. Measure the delay from every committed head to its
verified public checkpoint during the authorized acceptance drill.

### Organization access and recovery

A signed-in administrator requests `GET /api/log/archive` without parameters.
The server returns only that organization's opaque `bundle_id`, bundle record
`count` and signed `size` as of a committed checkpoint, or `archive: null` until
there is one. This response comes from an encrypted, organization-bound copy.
A restored database can show an older size. Compare it to the independent
checkpoint. The job refreshes the copy. The authoritative random binding and
its reverse mapping live only in the independent archive. No browser receives
the writer identity or chooses a storage path.

The custodian grants a reader role for exactly `org/<bundle_id>/` to the
organization's authorized principal. Public readers see the trust entry, hashes
and signed history. Whole-log verification requires the operator's private
entries and every stream. The custodian can recover a new, private directory
without the application database or its signing key. Provide a fresh production
identity through a private pipe to the command, never on the command line.

```sh
mendari log restore-archive --archive-token-stdin --dir recovered-log
mendari log verify --dir recovered-log --entry trusted-engine-entry.json
node dist/src/cli.js verify-dir recovered-log --entry trusted-engine-entry.json
```

Use an independently retained entry file with both verifiers. The last command
uses the compiled TypeScript verifier from `verifiers/log`. A recovery must
finish within the temporary session. A failed attempt can leave partial files.
Isolate that directory and retry into a new one. Track the expiry of every
version still needed by later heads. Have the custodian extend its lock before
expiry. The writer cannot do that.

## How it grows

About 2.6 GB per ten million events: an event's entry and its share of the tiles come to about
225 bytes for the engine's shorter events (measured on 20,000 synthetic events, 4.5 MB) and
256 at most for most. `heads.jsonl` adds a line of about 300 bytes for each minute the log grew,
and one a day otherwise. Nothing in the folder is ever deleted: plan the disk for the life of the
deployment, and copy it off the machine.

## Copying it off the machine

What is on the machine can be rewritten by whoever is root on it. A copy elsewhere holds against
that only if each copy keeps what the last one held: copy `backups/` (the database's backups and
the log's folder) off the machine on a schedule, from the other machine, where the site's
administrators cannot change the copy or the script. For the log's folder, each night:

```bash
#!/bin/sh
# On the backup host. SITE: the site's backups/log, as rsync reaches it; COPY: the copy here.
set -eu
SITE=mendari-host:/srv/mendari/deploy/site/backups/log
COPY=/srv/mendari-copies/log
ENTRY=/srv/mendari-copies/entry.json
NEXT=$COPY.next
refused() {
    echo "$*: the copy is kept as it was. Follow the incident runbook (the log)" >&2
    rm -rf "$NEXT"
    exit 1
}
# A night stopped between the two moves at its end left the copy as $COPY.last: put it back.
if [ ! -d "$COPY" ] && [ -d "$COPY.last" ]; then mv "$COPY.last" "$COPY"; fi
rm -rf "$NEXT" "$COPY.last"
mkdir -p "$COPY"
# The night's folder is made beside the copy, never in it: the copy's files that never change,
# linked (rsync writes a file anew and renames it in, so a linked file is never changed); then
# those the site has and the copy has not (one the copy has is left as it is, whatever the
# site's now holds: rsync skips it, and says nothing); then the three that grow, the site's.
GROW="--exclude heads.jsonl --exclude checkpoint --exclude log-keys.json"
rsync -a --link-dest="$COPY" $GROW "$COPY/" "$NEXT/"
rsync -a --ignore-existing $GROW "$SITE/" "$NEXT/"
rsync -a --include heads.jsonl --include checkpoint --include log-keys.json --exclude '*' \
    "$SITE/" "$NEXT/"
if [ ! -f "$NEXT/heads.jsonl" ]; then
    [ ! -f "$COPY/heads.jsonl" ] || refused "the site's heads.jsonl is gone"
    rm -rf "$NEXT"
    echo "the site has no head exported yet: nothing to copy"
    exit 0
fi
# heads.jsonl is only appended to: the site's must begin with the copy's, byte for byte.
if [ -f "$COPY/heads.jsonl" ] &&
    ! head -c "$(($(wc -c <"$COPY/heads.jsonl")))" "$NEXT/heads.jsonl" |
    cmp -s - "$COPY/heads.jsonl"; then
    refused "the site's heads.jsonl does not extend the copy's"
fi
# log-keys.json only grows: the site's must be the copy's with introductions added, if any.
if [ -f "$COPY/log-keys.json" ] &&
    ! python3 - "$COPY/log-keys.json" "$NEXT/log-keys.json" <<'EOF'; then
import json, sys
kept, now = (json.load(open(path)) for path in sys.argv[1:])
before, after = kept.pop("introductions", []), now.pop("introductions", [])
sys.exit(0 if kept == now and after[: len(before)] == before else 1)
EOF
    refused "the site's log-keys.json does not extend the copy's"
fi
# The night's folder whole (where Mendari is installed): every head, tile, entry and key.
mendari log verify --dir "$NEXT" --entry "$ENTRY" || refused "the site's folder does not verify"
mv "$COPY" "$COPY.last"
mv "$NEXT" "$COPY"
rm -rf "$COPY.last"
```

Nothing reaches the copy before the night's folder, made beside it, has passed every check: a
`heads.jsonl` that is the copy's with lines added (else a rewrite on the site), a `log-keys.json`
that is the copy's with introductions added, and `mendari log verify` over the whole folder (it
refuses a tile, an entry, a key document or a head line that does not hold: a line torn by a power
cut on the site among them). A tile already copied is never taken again: a tile changed on the
site never reaches the copy, and `mendari log verify` then names it in the site's folder, not the
copy's. A refused night says why on its error output, exits 1 and leaves the copy as it was. Run it
from the backup host's scheduler, and keep its output.

- **A torn line on the site** (the jobs say `heads.jsonl ends in a torn line`) is refused until the
  site follows the runbook's repair; the next night after it, the copy goes on.
- **After a restore** the site's log has a new name, and the copy refuses it (`does not extend the
  copy's`): the copy is the old log's. Move it aside, as the site did
  (`mv /srv/mendari-copies/log /srv/mendari-copies/log-before-<time>`), and the next night begins
  the new log's copy. The site's `backups/log-before-<time>` holds the old log to the restore:
  copy it once into a folder of its own and run `mendari log verify` on it; its `heads.jsonl`
  begins with the old copy's.
- **Before the site's first export** there is nothing to copy, and the script says so.

## Optionally: the head lines in the host's system log

The head lines are in the jobs container's output. To keep them in the host's system log as
well, where the machine's own logging keeps them apart from Docker, give the `jobs` service its
own logging driver: in `deploy/site/docker-compose.yml`, replace the `jobs` service's
`logging: *logging` with

```yaml
    logging:
      driver: journald   # or: syslog
      options:
        tag: mendari-jobs
```

and run `./mendari-site start`. Then `journalctl -t mendari-jobs | grep 'log: appended'` lists
them (Docker 20.10 and later still shows them to `./mendari-site logs jobs`). The change is to a
file of the release: make it again after an upgrade that brings a new `docker-compose.yml`.
