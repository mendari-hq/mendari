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
folder, does not hold. `origin`: the database's log has another name than the one the engine is
configured with (`MENDARI_LOG_ORIGIN`), which only a change of the database alone makes. Follow the
[incident runbook](incident-runbook.md): keep the database and the folder as they are. From then
on the engine signs nothing that does not extend the head the jobs sent (`log.untrusted`),
restarted or not.

After a restore from a backup the log has a new name (`mendari log reopen`, which
`mendari-site restore` runs, and which sets `MENDARI_LOG_ORIGIN` to it). The engine, configured
with that name, says the folder holds another log's export, and the jobs keep it beside, as
`backups/log-before-<time>`, begin a new one, and say so on their error output. Keep both.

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
`node dist/src/cli.js verify-dir backups/log --entry entry.json`. Both hold the whole tree in
memory while they check it, about linearly in its leaves: measured on folders of 300,001 and
1,000,001 leaves, `mendari log verify` took 0.20 and 0.57 GB of memory (2 and 8 seconds), the second
verifier 0.48 and 1.07 GB (8 and 25 seconds). Give the machine that checks a folder about 0.6 GB
per million leaves for the first and 1.1 GB per million for the second: about 6 GB and 10 GB for
a site of ten million events. A client of the API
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
mkdir -p "$COPY" "$COPY.incoming"
# The files that never change: those not here yet are copied; one already here is left as it
# is, whatever the site's now holds (rsync skips it, and says nothing).
rsync -a --ignore-existing --exclude heads.jsonl --exclude checkpoint --exclude log-keys.json \
    "$SITE/" "$COPY/"
# heads.jsonl is only appended to: the site's must begin with the copy's, byte for byte.
rsync -a "$SITE/heads.jsonl" "$SITE/checkpoint" "$SITE/log-keys.json" "$COPY.incoming/"
if [ -f "$COPY/heads.jsonl" ] &&
    ! head -c "$(($(wc -c <"$COPY/heads.jsonl")))" "$COPY.incoming/heads.jsonl" |
    cmp -s - "$COPY/heads.jsonl"; then
    echo "the site's heads.jsonl does not extend the copy's: the copy is kept as it was." \
        "Follow the incident runbook (the log)" >&2
    exit 1
fi
mv "$COPY.incoming/heads.jsonl" "$COPY.incoming/checkpoint" "$COPY.incoming/log-keys.json" \
    "$COPY/"
mendari log verify --dir "$COPY" --entry /srv/mendari-copies/entry.json
```

The first `rsync` copies the files that never change, and skips one already copied: it keeps the
copy's, silently, so a tile changed on the site never reaches the copy. The check before the
three files that grow refuses a `heads.jsonl` that is not the copy's with lines added (a rewrite
on the site), and says so; the copy is not changed. `mendari log verify` (where Mendari is
installed) then checks the copy whole: it refuses a tile, an entry or a key document that does
not hold. Run it from the backup host's scheduler, and keep its output.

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
