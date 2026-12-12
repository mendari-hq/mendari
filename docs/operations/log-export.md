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
more memory for many distinct streams or recalls. The TypeScript verifier still loads
the tree, using 0.48 and 1.07 GB in the earlier trial. Allow about 1.1 GB per million
leaves for that verifier. See [the measurements](../decisions/ADR-0039-the-log.md).

A client of the API
(`mendari.client`, [Using the API](../guides/api.md)) given the folder's address checks that the
heads it was served are the ones exported.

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
