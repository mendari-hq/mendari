#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
#
# Mendari's scheduled jobs on one machine (docker-compose.yml, service `jobs`), in the
# database's own image: a POSIX shell, pg_dump of the database's version, and busybox.
#
#   jobs.sh daily                  the log's export every minute, and every job once a day,
#                                  for as long as it runs
#   jobs.sh once                   every job once; exit 1 when one failed
#   jobs.sh log                    the log's export now; exit 1 when it failed
#   jobs.sh backup                 a backup now; exit 1 when it failed
#   jobs.sh check-stopped ID       confirm the stopped database and print its ID
#   jobs.sh upgrade-backup ID [rollback]   stopped backup, printing its exact name
#   jobs.sh forks                  exit 1 when the audit trail holds a fork; read-only
#   jobs.sh restore-into DB FILE   a new database DB holding the backup FILE (in /backups)
#   jobs.sh swap DB KEPT LIVE_ID STAGED_ID   DB takes the live database's place, kept as KEPT:
#                                  both names change, or neither
#   jobs.sh drop DB                drop a database a restore made
#   jobs.sh archive-on | archive-off   what the continuous archive needs of the database (a role
#                                  that can only read the log, and the most log kept for it), and
#                                  its removal
#   jobs.sh seed FILE              the backup FILE as this new cluster's own database, where the
#                                  one before was lost; nothing when it is there already
#
# The jobs, in order:
#   1. retention: delete kept inputs and notes past their retention, and the agent store's
#      files no version names (what a refused upload or a crash left).
#   2. checkpoint: verify the audit trail from its last checkpoint and record the next one.
#   3. monitor: check each organization's agents for drift, and send the alerts still waiting.
#      The engine keeps the day: each call goes on where the last stopped, and a finished day
#      does nothing, so the route is called until none is left: MONITOR_CALLS calls that start
#      organizations at most, and while another run holds the ones left, a call a minute, five
#      minutes in all at most (a claim a crashed run left is taken again once five minutes old).
#   4. log: the log's export (below), with the daily run's head appended where the log did not
#      grow since the last.
#   5. backup: pg_dump the database, read the file back, drop the backups past their days, but
#      the last stopped upgrade backup (named in .upgrade). Going back across a migration or
#      the retry change requires that exact dump.
#
# The log's export (ADR-0039, point 6; docs/spec/log.md section 8.2), every minute: the engine's
# signed head, the tiles and entries behind it and the log's keys, in /backups/log, where whoever
# can write only the database cannot rewrite them. The engine (which cannot write here) is sent
# the last head exported and the keys, checks that its newest head extends them, and answers a tar
# of what to write, or why not. A file already here is never changed (a tile that would is
# refused, and nothing is written), heads.jsonl is only appended to, and the head's line (its
# log, size, root and time) is said each time one is appended: the machine's log keeps it. A
# refusal is the log's incident: said, and the container is unhealthy (.log-status) until an
# export passes. After a restore the log has a new name: the old export is kept beside, as
# log-before-<time>, and a new one begun, which is said on stderr. The folder reaches the disk in
# the order the format needs (synced after the tiles and keys, after the line, after checkpoint).
# What a crash or a full disk left (a last line with no end, a file cut short) is said as such,
# and never repaired here: the incident runbook says how.
#
# The continuous archive (archive.sh), when it is on, runs apart. Every minute this reads what it
# left: the time up to which every commit is in the archive, and what is wrong with it. One older
# than ARCHIVE_LATE seconds, or anything wrong, is said, and the container is unhealthy
# (.archive-status) until it is put right. The daily run says it too, and fails by it.
#
# The first three are the engine's own scheduled routes, called with the jobs' secret: the
# engine records each run (the System view shows them), and it is the engine that tells the
# alert webhook when the audit trail does not verify. Nothing here is passed over: a job that
# fails is said on stderr, the run ends "failed" (the container turns unhealthy until a run
# passes), and `once` and `backup` exit 1. An engine too busy now (HTTP 503, ADR-0029: its
# database busy, nothing done) is asked again, BUSY_TRIES times in all, each a while after the
# last; every route here may be asked again (each goes on where the last call stopped).
#
# The secret is in this container's process list while a route is called. It is of use only on
# this machine's own Docker network: the front refuses /api/internal/ from outside (proxy.conf).

set -u

ENGINE_URL=${ENGINE_URL:-http://engine:8000}
BACKUPS=${BACKUPS:-/backups}
KEEP_DAYS=${BACKUP_KEEP_DAYS:-14}
STATUS=$BACKUPS/.jobs-status
LOG_STATUS=$BACKUPS/.log-status
LAST_RUN=$BACKUPS/.jobs-last-run
LOG_DIR=$BACKUPS/log
LOG_LOCK=$BACKUPS/.log-lock
LOOP=0 # 1 in the jobs loop (daily), the jobs container's first process
DAY=86400
# The log is exported this often, and the day's jobs run when a day has passed since the last
# run: a restart of the machine does not run them again, and never sends an alert twice.
MINUTE=60
# How long one route may take: the monitor is given three minutes by the engine itself.
PATIENCE=900
# The export's lock is taken from a holder that is gone (killed with its container) at once, and
# from any once this many minutes old: past the patience of the export's two requests, so never
# from an export still waiting for the engine.
LOG_LOCK_STALE=$((2 * PATIENCE / 60 + 1))
# How many times the monitor's route is called in a run when each call starts organizations, at
# most (each call starts no organization after three minutes, and leaves the rest to the next).
MONITOR_CALLS=${MONITOR_CALLS:-6}
# A call that starts none while some are left: another run holds them, and its claims are taken
# again once five minutes old (the engine's MONITOR_CLAIM_SECONDS), so the next call waits this
# long, and the waits come to MONITOR_WAIT at most.
MONITOR_PAUSE=${MONITOR_PAUSE:-60}
MONITOR_WAIT=${MONITOR_WAIT:-300}
# A route the engine answers 503 is asked again this many times in all, BUSY_WAIT seconds after
# the last: the longest Retry-After Mendari gives (1 to 3 s), since busybox's wget shows no header
# of a refusal. Five tries outlast a frozen holder of a row the route waits for, which the
# database ends after its idle bound (MENDARI_DB_IDLE_S, 15 s).
BUSY_TRIES=${BUSY_TRIES:-5}
BUSY_WAIT=3
# How far behind the archive may be before it is said: half of what a recovery may lose.
ARCHIVE_LATE=${ARCHIVE_LATE:-60}
ARCHIVE_STATUS=$BACKUPS/.archive-status
# The most log the database keeps for an archive that does not take it, then goes on without.
ARCHIVE_LOG_KEPT=${ARCHIVE_LOG_KEPT:-4GB}
BEGAN=$(date +%s)

failed=0

say() {
    printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

problem() {
    say "FAILED: $*" >&2
    failed=1
}

# ask METHOD PATH: one request for a scheduled route, with the jobs' secret: the engine's answer
# on stdout, and its status line (and, when it went well, its headers) on stderr.
ask() {
    if [ "$1" = POST ]; then
        wget -q -S -T "$PATIENCE" -O - --post-data '' \
            --header "Authorization: Bearer $CRON_SECRET" "$ENGINE_URL$2"
    else
        wget -q -S -T "$PATIENCE" -O - --header "Authorization: Bearer $CRON_SECRET" \
            "$ENGINE_URL$2"
    fi
}

# wait_busy PATH: wait before PATH, refused with a 503, is asked again. It fails, and says why,
# where the recovery journal keeps the engine from answering: asking again changes nothing. Where
# it only takes no erasure (its custodian is away, or it is full), retention alone is refused, and
# can be asked again. Only
# the readiness route's body says either, and busybox's wget shows no body of a refusal: nc does. Its
# input stays open for the wait, since the engine hangs up on a caller that closes first.
wait_busy() {
    at=${ENGINE_URL#*://}
    at=${at%%/*}
    case $at in *:*) port=${at##*:} ;; *) port=80 ;; esac
    body=$(
        {
            trap '' PIPE
            printf 'GET /api/health/ready HTTP/1.0\r\nHost: %s\r\n\r\n' "$at" 2>/dev/null
            sleep "$BUSY_WAIT"
        } | nc -w "$BUSY_WAIT" "${at%:*}" "$port" 2>/dev/null
    ) || true
    case $body in
    *'"database":"erasures_'*)
        say "the engine answers no request because of the recovery journal (HTTP 503 at $1). ./mendari-site status says what to do" >&2
        return 1
        ;;
    *'"journal":"unavailable"'*)
        if [ "$1" = /api/internal/retention ]; then
            say "nothing is erased while the recovery journal takes no erasure (HTTP 503 at $1), its custodian away or the journal full: asking again. ./mendari-site status says what to do" >&2
            return 0
        fi
        ;;
    esac
    say "the engine was busy (HTTP 503) at $1: asking again" >&2
}

# call METHOD PATH: the engine's answer to a scheduled route on stdout. It fails unless the
# engine answered that the request went well; one too busy now (503) is asked again first.
call() {
    status=$(mktemp) || return 1
    tries=1
    while :; do
        if answer=$(ask "$1" "$2" 2>"$status"); then
            rm -f "$status"
            printf '%s\n' "$answer"
            return 0
        fi
        if [ "$tries" -ge "$BUSY_TRIES" ] || ! grep -q '^ *HTTP/[0-9.]* 503 ' "$status"; then
            rm -f "$status"
            return 1
        fi
        wait_busy "$2" || return 1
        tries=$((tries + 1))
    done
}

wait_for_engine() {
    tries=0
    # Liveness (ADR-0029). An engine before 0.2.2 has no such route, and a rollback runs one
    # under these jobs: it is asked /api/health, as before.
    until wget -q -T 5 -O /dev/null "$ENGINE_URL/api/health/live" ||
        wget -q -T 5 -O /dev/null "$ENGINE_URL/api/health"; do
        tries=$((tries + 1))
        if [ "$tries" -ge 60 ]; then
            problem "the engine did not answer at $ENGINE_URL"
            return 1
        fi
        sleep 5
    done
}

retention() {
    # The kept inputs and notes commit first. The sweeps after them fail
    # independently.
    if ! body=$(call GET /api/internal/retention); then
        problem "retention: kept inputs past their retention were not deleted"
        return
    fi
    case $body in
    *'"store_files":"failed"'*|*'"later_notes":"failed"'*|*'"erased_datasets":"failed"'*|*'"invitation_addresses":"failed"'*|*'"store_uploads":"failed"'*|*'"idle_jobs":"failed"'*|*'"expired_access":"failed"'*)
        say "retention: kept inputs and notes past their retention were deleted"
        ;;
    *)
        say "retention: kept inputs and notes past their retention, and unnamed store files, were deleted"
        ;;
    esac
    case $body in
    *'"store_files":"failed"'*)
        problem "retention: the agent store's unnamed files were not deleted (the next run tries again)"
        ;;
    esac
    case $body in
    *'"later_notes":"failed"'*)
        problem "retention: later note cleanup failed (the next run tries again)"
        ;;
    esac
    case $body in
    *'"erased_datasets":"failed"'*)
        problem "retention: improvement dataset cleanup failed (the next run tries again)"
        ;;
    esac
    case $body in
    *'"invitation_addresses":"failed"'*)
        problem "retention: invitation address cleanup failed (the next run tries again)"
        ;;
    esac
    case $body in
    *'"store_uploads":"failed"'*)
        problem "retention: temporary upload cleanup failed (the next run tries again)"
        ;;
    esac
    case $body in
    *'"idle_jobs":"failed"'*)
        problem "retention: idle evaluation job cleanup failed (the next run tries again)"
        ;;
    esac
    case $body in
    *'"expired_access":"failed"'*)
        problem "retention: expired sign-in and token cleanup failed (the next run tries again)"
        ;;
    esac
}

checkpoint() {
    if ! body=$(call GET /api/internal/checkpoint); then
        problem "checkpoint: the audit trail was not checked"
        return
    fi
    case $body in
    *'"ok":true'*)
        say "checkpoint: the audit trail verifies from its last checkpoint"
        ;;
    *)
        problem "checkpoint: THE AUDIT TRAIL DOES NOT VERIFY. The engine has told the alert" \
            "webhook, if one is set. Hold all automation, keep the database as it is, and" \
            "follow docs/operations/incident-runbook.md"
        ;;
    esac
}

# number KEY JSON: the whole number the engine's answer gives KEY (nothing when it gives none).
number() {
    printf '%s' "$2" | sed -n "s/.*\"$1\":\([0-9][0-9]*\).*/\1/p"
}

monitor() {
    calls=0
    started=0
    waited=0
    lost=0
    while :; do
        calls=$((calls + 1))
        if ! body=$(call GET /api/internal/monitor); then
            problem "monitor: the agents were not checked for drift"
            return
        fi
        case $body in
        *'"not_delivered":0'*) ;;
        *) lost=1 ;;
        esac
        left=$(number left "$body")
        checked=$(number monitored "$body")
        if [ "${left:-0}" -eq 0 ]; then
            break
        fi
        if [ "$(number organizations "$body")" != 0 ]; then
            # It ran out of time with some left: the next call goes on at once.
            started=$((started + 1))
            [ "$started" -lt "$MONITOR_CALLS" ] || break
        else
            # It started none: another run holds the ones left, until it finishes them or its
            # claims are old enough to be taken again.
            [ "$waited" -lt "$MONITOR_WAIT" ] || break
            sleep "$MONITOR_PAUSE"
            waited=$((waited + MONITOR_PAUSE))
        fi
    done
    if [ "$lost" -ne 0 ]; then
        problem "monitor: an alert could not be delivered to the alert webhook"
    fi
    if [ "${left:-0}" -eq 0 ]; then
        say "monitor: the agents of ${checked:-0} organization(s) were checked for drift today, and none is left"
    else
        problem "monitor: the agents of ${checked:-0} organization(s) were checked for drift today, and $left were not, after $calls calls: they are left for tomorrow's run, and the System view says so"
    fi
}

# send PATH SENT OUT: a scheduled route asked with the file SENT as its body, the answer in the
# file OUT. 0: it went well; 2: the engine has no such route (404); 3: it was refused (401: the
# secret, or an engine that has no such route and asks to sign in for it); 1 otherwise. One too
# busy now (503) is asked again first.
send() {
    status=$(mktemp) || return 1
    tries=1
    while :; do
        if wget -q -S -T "$PATIENCE" -O "$3" --post-file "$2" \
            --header "Authorization: Bearer $CRON_SECRET" "$ENGINE_URL$1" 2>"$status"; then
            rm -f "$status"
            return 0
        fi
        if grep -q 'HTTP/[0-9.]* 404 ' "$status"; then
            rm -f "$status"
            return 2
        fi
        if grep -q 'HTTP/[0-9.]* 401 ' "$status"; then
            rm -f "$status"
            return 3
        fi
        if [ "$tries" -ge "$BUSY_TRIES" ] || ! grep -q '^ *HTTP/[0-9.]* 503 ' "$status"; then
            rm -f "$status"
            return 1
        fi
        wait_busy "$1" || return 1
        tries=$((tries + 1))
    done
}

# route_known PATH: whether the engine has the route PATH, asked so that one that has it answers
# 422 (what it is asked is not what it takes) before it reads any credential.
route_known() {
    known=$(mktemp) || return 0
    wget -q -S -T "$PATIENCE" -O /dev/null --post-data '' "$ENGINE_URL$1" 2>"$known"
    if grep -q 'HTTP/[0-9.]* 422 ' "$known"; then
        rm -f "$known"
        return 0
    fi
    rm -f "$known"
    return 1
}

# put FROM TO: the file FROM as TO, whole or not at all (copied beside it, then renamed).
put() {
    mkdir -p "$(dirname "$2")" && cp "$1" "$2.partial" && mv -f "$2.partial" "$2"
}

# bytes FILE: FILE's size in bytes, as a number.
bytes() {
    echo $(($(wc -c <"$1")))
}

# cut_short THERE SENT: whether the file THERE holds the start of SENT and less (a write a crash or
# a full disk lost), rather than other bytes.
cut_short() {
    [ "$(bytes "$1")" -lt "$(bytes "$2")" ] && head -c "$(bytes "$1")" "$2" | cmp -s - "$1"
}

# synced: what was written to the log's folder on the disk: its filesystem's (busybox's sync -f),
# else every one's.
synced() {
    sync -f "$LOG_DIR" 2>/dev/null || sync
}

# unwritten: a write to the log's folder failed.
unwritten() {
    problem "log: backups/log could not be written (is the disk full?): nothing more was written;" \
        "the next export goes on from what is there"
    return 1
}

# applied DIR: what the engine answered (unpacked in DIR) written to the log's folder, in this
# order, each part on the disk before the next: the tiles and entries and log-keys.json, the head
# appended to heads.jsonl, checkpoint. A file already there that would change is refused before
# anything is written; one that holds the start of what would be written was cut short (by a
# crash or a full disk), and is said as such. A file that holds what would be written is left.
applied() {
    files=$(cd "$1" && find tile -type f 2>/dev/null | sort) || return 1
    for file in $files; do
        if [ -e "$LOG_DIR/$file" ] && ! cmp -s "$1/$file" "$LOG_DIR/$file"; then
            if cut_short "$LOG_DIR/$file" "$1/$file"; then
                problem "log: $file in backups/log is cut short, a write lost to a crash or a" \
                    "full disk: nothing was written. Copy backups/log aside, then follow" \
                    "docs/operations/incident-runbook.md (the log's export, cut short)"
            else
                problem "log: $file in backups/log would change: nothing was written. A file the" \
                    "export wrote never changes: keep the folder as it is, and follow" \
                    "docs/operations/incident-runbook.md (the log)"
            fi
            return 1
        fi
    done
    wrote=0
    for file in $files; do
        [ ! -e "$LOG_DIR/$file" ] || continue
        put "$1/$file" "$LOG_DIR/$file" || unwritten || return 1
        wrote=1
    done
    if [ -f "$1/log-keys.json" ] && ! cmp -s "$1/log-keys.json" "$LOG_DIR/log-keys.json"; then
        put "$1/log-keys.json" "$LOG_DIR/log-keys.json" || unwritten || return 1
        wrote=1
    fi
    # Before a line, always: what it covers may be a killed run's, renamed in and never synced.
    if [ "$wrote" = 1 ] || [ -f "$1/append" ]; then
        synced || unwritten || return 1
    fi
    if [ -f "$1/append" ]; then
        cat "$1/append" >>"$LOG_DIR/heads.jsonl" && synced || unwritten || return 1
    fi
    if [ -f "$1/checkpoint" ] && ! cmp -s "$1/checkpoint" "$LOG_DIR/checkpoint"; then
        put "$1/checkpoint" "$LOG_DIR/checkpoint" && synced || unwritten || return 1
    fi
}

# exported DAILY ANEW: one export of the log (DAILY 1: the daily run's), asked again once with
# nothing sent where the folder holds another log's (ANEW 1: this is that). 0: written, or
# nothing to; 1: it failed, said.
exported() {
    # A last line with no end: a crash or a full disk in the middle of its append. Never cut here.
    if [ -s "$LOG_DIR/heads.jsonl" ] &&
        [ "$(($(tail -c 1 "$LOG_DIR/heads.jsonl" | wc -l)))" -ne 1 ]; then
        problem "log: backups/log/heads.jsonl ends in a torn line, a crash or a full disk while a" \
            "head was appended: nothing was sent. Copy backups/log aside, then follow" \
            "docs/operations/incident-runbook.md (the log's export, a torn line)"
        return 1
    fi
    work=$(mktemp -d) || {
        problem "log: no room to receive the log's export"
        return 1
    }
    mkdir "$work/answer"
    : >"$work/sent"
    # The last head exported and the log's keys: what the engine checks its head extends.
    if [ -s "$LOG_DIR/heads.jsonl" ]; then
        tail -n 1 "$LOG_DIR/heads.jsonl" >"$work/sent"
        [ ! -f "$LOG_DIR/log-keys.json" ] || cat "$LOG_DIR/log-keys.json" >>"$work/sent"
    fi
    send "/api/internal/log/export?daily=$1" "$work/sent" "$work/tar"
    case $? in
    0) ;;
    2)
        rm -rf "$work"  # an engine before the log's export: nothing to write
        return 0
        ;;
    3)
        rm -rf "$work"
        # An engine before the log's export answers 401 to it, as to any route it does not
        # know: it asks to sign in. One that has the route checks what it is asked before the
        # secret, so a daily it does not take is answered 422 there, whatever the secret.
        if ! route_known "/api/internal/log/export?daily=2"; then
            return 0
        fi
        problem "log: the engine refused the jobs' secret for the log's export"
        return 1
        ;;
    *)
        rm -rf "$work"
        problem "log: the engine did not answer the log's export"
        return 1
        ;;
    esac
    # Only plain names under the folder: none that climbs out of it.
    if ! names=$(tar -tf "$work/tar") || printf '%s\n' "$names" | grep -q -e '^/' -e '\.\.'; then
        rm -rf "$work"
        problem "log: the engine's answer to the log's export is not a tar of its files"
        return 1
    fi
    tar -xf "$work/tar" -C "$work/answer" || {
        rm -rf "$work"
        problem "log: the engine's answer to the log's export could not be unpacked"
        return 1
    }
    result=$(cat "$work/answer/result" 2>/dev/null)
    rm -f "$work/answer/result"
    outcome=0
    anew=0
    case $result in
    none) ;;
    "same "*)
        applied "$work/answer" || outcome=1
        ;;
    "appended "*)
        if applied "$work/answer"; then
            say "log: appended ${result#appended }"
        else
            outcome=1
        fi
        ;;
    another-log)
        if [ "$2" = 1 ]; then
            problem "log: the engine names another log twice"
            outcome=1
        else
            kept=log-before-$(date -u +%Y%m%dT%H%M%SZ)
            if mv "$LOG_DIR" "$BACKUPS/$kept"; then
                say "log: backups/log holds the export of another log (a restore gave the log" \
                    "a new name): kept as backups/$kept, and a new one begun" >&2
                mkdir -p "$LOG_DIR"
                anew=1
            else
                problem "log: the export of another log could not be kept apart"
                outcome=1
            fi
        fi
        ;;
    "refused "*)
        why=${result#refused }
        code=${why%% *}
        [ "$code" = "$why" ] || code="$code at ${why#* }"
        problem "log: THE LOG'S EXPORT WAS REFUSED ($code): the engine's newest head does not" \
            "extend the last one exported, and nothing was written. Keep the database and" \
            "backups/log as they are, and follow docs/operations/incident-runbook.md (the log)"
        outcome=1
        ;;
    *)
        problem "log: the engine's answer to the log's export is not understood"
        outcome=1
        ;;
    esac
    rm -rf "$work"
    if [ "$anew" = 1 ]; then
        exported "$1" 1
        return
    fi
    return "$outcome"
}

# started PID: when the process PID started, as /proc says (-: where there is none).
started() {
    since=$(sed -n 's/^.*) //p' "/proc/$1/stat" 2>/dev/null | cut -d' ' -f20)
    printf '%s\n' "${since:--}"
}

# holder: who takes the lock: this machine's (the container's) name, this shell and its start.
holder() {
    printf '%s %s %s\n' "$(hostname 2>/dev/null || echo -)" "$$" "$(started "$$")"
}

# holder_gone: whether the lock names a holder that runs no more: on this machine (a run killed
# with its container, whose processes all went with it), its process is not there, or another
# process has its number, or it is this shell, which holds no lock while it asks for one; on
# another, to the jobs loop (LOOP 1), which is the jobs container's first process: only a run in
# that same container exports besides it, so a lock from another was left by a container
# `compose up` recreated, now gone.
holder_gone() {
    [ -f "$LOG_LOCK/holder" ] || return 1
    read -r host pid since <"$LOG_LOCK/holder" || return 1
    if [ "$host" != "$(hostname 2>/dev/null || echo -)" ]; then
        [ "$LOOP" = 1 ]
        return
    fi
    case $pid in '' | *[!0-9]*) return 1 ;; esac
    [ "$pid" != "$$" ] || return 0
    if [ -d /proc/self ]; then
        [ -d "/proc/$pid" ] || return 0
    else
        kill -0 "$pid" 2>/dev/null || return 0
    fi
    [ "$since" != - ] && [ "$(started "$pid")" != "$since" ]
}

# log_locked: the export's lock, one export at a time (the loop's, and one run by hand), a
# directory made or not at once, which names its holder. One whose holder is gone is taken at
# once; any once LOG_LOCK_STALE minutes old.
log_locked() {
    tries=0
    until mkdir "$LOG_LOCK" 2>/dev/null; do
        if holder_gone ||
            [ -n "$(find "$LOG_LOCK" -maxdepth 0 -mmin +"$LOG_LOCK_STALE" 2>/dev/null)" ]; then
            rm -f "$LOG_LOCK/holder"
            rmdir "$LOG_LOCK" 2>/dev/null && continue
        fi
        tries=$((tries + 1))
        [ "$tries" -le 60 ] || return 1
        sleep 1
    done
    holder >"$LOG_LOCK/holder" 2>/dev/null || true
}

# log_unlocked: the export's lock given back.
log_unlocked() {
    rm -f "$LOG_LOCK/holder"
    rmdir "$LOG_LOCK"
}

# export_log DAILY: the log's export, and .log-status: the container is unhealthy while the
# last one failed.
export_log() {
    umask 077
    if ! log_locked; then
        problem "log: another export held backups/log for a minute"
        printf 'failed\n' >"$LOG_STATUS"
        return 1
    fi
    mkdir -p "$LOG_DIR"
    if exported "$1" 0; then
        log_unlocked
        printf 'ok\n' >"$LOG_STATUS"
        return 0
    fi
    log_unlocked
    printf 'failed\n' >"$LOG_STATUS"
    return 1
}

# watch_archive [daily]: whether the continuous archive is whole up to a moment ago, and whether
# it broke since a daily run last looked: said every minute until the next one, which fails by it.
watch_archive() {
    if [ -z "${SITE_ARCHIVE_ID:-}" ]; then
        rm -f "$ARCHIVE_STATUS"
        return 0
    fi
    wrong=$(cat "$BACKUPS/.archive-problem" 2>/dev/null)
    proved=$(cat "$BACKUPS/.archive-proved" 2>/dev/null)
    case $proved in '' | *[!0-9]*) proved=0 ;; esac
    behind=$(($(date +%s) - proved))
    if [ -z "$wrong" ] && [ "$behind" -le "$ARCHIVE_LATE" ]; then
        broke=$(cat "$BACKUPS/.archive-gap" 2>/dev/null)
        if [ -n "$broke" ]; then
            problem "archive: THE CONTINUOUS ARCHIVE HAS $broke. It is whole again since."
            printf 'failed\n' >"$ARCHIVE_STATUS"
            [ "${1:-}" != daily ] || rm -f "$BACKUPS/.archive-gap"
            return 1
        fi
        printf 'ok\n' >"$ARCHIVE_STATUS"
        return 0
    fi
    # The machine just started: the archive starts after the jobs, and has not proved anything.
    [ "$LOOP" = 0 ] || [ $(($(date +%s) - BEGAN)) -gt "$ARCHIVE_LATE" ] || return 0
    if [ "$proved" = 0 ]; then
        since="nothing is archived yet"
    else
        since="what was done in the last $behind s is not known to be in it"
    fi
    problem "archive: THE CONTINUOUS ARCHIVE IS NOT WHOLE: $since." \
        "${wrong:-./mendari-site logs archive says why}"
    printf 'failed\n' >"$ARCHIVE_STATUS"
    return 1
}

# report OUTCOME: tell the engine how the backup ended, for the System view.
report() {
    call POST "/api/internal/backup?outcome=$1" >/dev/null ||
        say "the backup's outcome ($1) could not be reported to the engine" >&2
}

# Retain the last stopped upgrade backup, including on engine-only retry cutovers.
prune() {
    # Never prune during an interrupted migration, including if its note was lost.
    [ ! -e "$BACKUPS/.upgrade-pending" ] || return 0
    [ ! -e "$BACKUPS/.restore-pending" ] || return 0
    noted=$(sed -n 's/^backup=//p' "$BACKUPS/.upgrade" 2>/dev/null | tail -n 1)
    find "$BACKUPS" -maxdepth 1 -name 'mendari-*.dump' -mtime "+$KEEP_DAYS" |
        while IFS= read -r old; do
            [ "${old##*/}" = "$noted" ] || rm -f "$old"
        done
}

# The timestamp is also the lower bound for the restore's audit export. Never
# overwrite a dump on a same-second collision, including the upgrade's own copy.
dump() {
    umask 077
    stamp=$(date -u +%Y%m%dT%H%M%SZ) || return 1
    kept=$BACKUPS/mendari-$stamp${2:-}.dump
    if [ -e "$kept" ]; then
        sleep 1
        stamp=$(date -u +%Y%m%dT%H%M%SZ) || return 1
        kept=$BACKUPS/mendari-$stamp${2:-}.dump
    fi
    partial=$(mktemp "$BACKUPS/.mendari-$stamp.XXXXXX") || return 1
    # For a cutover, also read the archive's data to the end. The table
    # of contents alone can survive a truncated dump.
    if pg_dump --format=custom --file "$partial" && pg_restore --list "$partial" >/dev/null &&
        { [ "${1:-}" != offline ] || pg_restore --exit-on-error --file=/dev/null "$partial"; } &&
        ln "$partial" "$kept"; then
        rm -f "$partial"
        return 0
    fi
    rm -f "$partial"
    return 1
}

backup() {
    if dump; then
        say "backup: $(basename "$kept")"
        prune
        report ok
    else
        problem "backup: the database could not be backed up, or the backup could not be read back"
        report failed
    fi
}

run_all() {
    failed=0
    say "the daily jobs start"
    if wait_for_engine; then
        retention
        checkpoint
        monitor
        export_log 1
    fi
    backup
    watch_archive daily || true
    date +%s >"$LAST_RUN"
    if [ "$failed" -eq 0 ]; then
        printf 'ok\n' >"$STATUS"
        say "the daily jobs passed"
    else
        printf 'failed\n' >"$STATUS"
        say "the daily jobs FAILED: read the lines above" >&2
    fi
    return "$failed"
}

# How long until the next run: a day after the last one, at once when none is on record (or
# the clock went back past it).
until_next() {
    last=$(cat "$LAST_RUN" 2>/dev/null || printf 0)
    case $last in '' | *[!0-9]*) last=0 ;; esac
    since=$(($(date +%s) - last))
    if [ "$last" -gt 0 ] && [ "$since" -ge 0 ] && [ "$since" -lt "$DAY" ]; then
        printf '%s\n' "$((DAY - since))"
    else
        printf '0\n'
    fi
}

# A database's name as a restore makes one: nothing a statement could misread.
database_name() {
    case $1 in
    '' | *[!a-z0-9_]*)
        say "not a database name a restore makes: $1" >&2
        exit 2
        ;;
    esac
}

case ${1:-daily} in
daily)
    LOOP=1
    pause=$(until_next)
    if [ "$pause" -gt 0 ]; then
        say "the daily jobs ran $((DAY - pause)) s ago: the next run is in $pause s"
    fi
    while :; do
        if [ "$(until_next)" -eq 0 ]; then
            run_all || true
        else
            failed=0
            export_log 0 || true
            watch_archive || true
        fi
        sleep "$MINUTE"
    done
    ;;
once)
    run_all
    ;;
log)
    export_log 0
    ;;
backup)
    backup
    [ "$failed" -eq 0 ]
    ;;
upgrade-backup | check-stopped)
    # With the engine stopped, nothing to report to and no pruning until
    # mendari-site has pinned this very dump in its durable upgrade record.
    # A surviving client or a prepared transaction can still write after
    # Compose reports a clean stop. The site owns this database exclusively.
    target=$(psql -XqAt -v ON_ERROR_STOP=1 -c "BEGIN READ ONLY; \
        SELECT system_identifier::text || '-' || oid::text FROM pg_control_system(), pg_database \
        WHERE datname = current_database() AND NOT pg_is_in_recovery() \
        AND NOT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database() \
            AND backend_type = 'client backend' AND pid <> pg_backend_pid()) \
        AND NOT EXISTS (SELECT 1 FROM pg_prepared_xacts WHERE database = current_database()); \
        ROLLBACK;") || exit 1
    if [ -z "$target" ] || [ "$target" != "${2:-}" ]; then
        say "the backup job could not confirm the same database with no other clients or prepared transactions" >&2
        exit 1
    fi
    case "$1:${3:-}" in
    check-stopped:) printf '%s\n' "$target"; exit 0 ;;
    upgrade-backup:) dump offline || exit 1 ;;
    # Keep the newer copy distinguishable when moved off the machine.
    upgrade-backup:rollback) dump offline -after-0.5.0 || exit 1 ;;
    *) exit 2 ;;
    esac
    basename "$kept"
    ;;
forks)
    # Whether two events were ever chained after the same one, asked in a read-only
    # transaction: a version whose start gives the chain its unique index cannot take a
    # database that holds such a fork (docs/operations/incident-runbook.md).
    found=$(psql -qAt -v ON_ERROR_STOP=1 -c "BEGIN READ ONLY; SELECT 1 FROM audit_events GROUP BY prev_hash HAVING COUNT(*) > 1 LIMIT 1; ROLLBACK;") || {
        say "the audit trail could not be read for forks" >&2
        exit 1
    }
    if [ -n "$found" ]; then
        say "THE AUDIT TRAIL HOLDS A FORK: two events are chained after the same one" >&2
        exit 1
    fi
    say "no fork in the audit trail"
    ;;
restore-into)
    database_name "${2:-}"
    case ${3:-} in
    mendari-*.dump) ;;
    *)
        say "a backup is named mendari-<time>.dump" >&2
        exit 2
        ;;
    esac
    psql -q -v ON_ERROR_STOP=1 -d postgres -c "CREATE DATABASE \"$2\"" &&
        pg_restore --no-owner --exit-on-error --dbname "$2" "$BACKUPS/$3"
    ;;
swap)
    database_name "${PGDATABASE:-}"
    database_name "${2:-}"
    database_name "${3:-}"
    # Serialize an outstanding request with a retry. Recheck both identities
    # in the transaction that renames the databases, including on a lost reply.
    for identity in "${4:-}" "${5:-}"; do
        case "$identity" in
        '' | *[!0-9-]*) exit 2 ;;
        esac
        printf '%s\n' "$identity" | grep -Eq '^[0-9]+-[0-9]+$' || exit 2
    done
    [ "$4" != "$5" ] || exit 2
    psql -Xq -v ON_ERROR_STOP=1 --single-transaction -d postgres \
        -c "SET LOCAL lock_timeout = '5s'" \
        -c "SELECT pg_advisory_xact_lock(638435091, 1)" \
        -c "DO \$\$ BEGIN IF NOT EXISTS ( \
                SELECT 1 FROM pg_control_system(), pg_database a, pg_database b \
                WHERE NOT pg_is_in_recovery() AND a.datname = '$PGDATABASE' AND b.datname = '$2' \
                AND system_identifier::text || '-' || a.oid::text = '$4' \
                AND system_identifier::text || '-' || b.oid::text = '$5') \
            THEN RAISE EXCEPTION 'restore databases changed'; END IF; END \$\$" \
        -c "ALTER DATABASE \"$PGDATABASE\" RENAME TO \"$3\"" \
        -c "ALTER DATABASE \"$2\" RENAME TO \"$PGDATABASE\""
    ;;
drop)
    database_name "${2:-}"
    psql -q -v ON_ERROR_STOP=1 -d postgres -c "DROP DATABASE IF EXISTS \"$2\""
    ;;
archive-on)
    # No password: pg_hba.conf lets the role in only from the database container's own
    # 127.0.0.1, to read the log and to `postgres`, and it is granted no table. The setting
    # bounds what a stalled archive costs the database's disk (tests/test_archiver.py).
    psql -Xq -v ON_ERROR_STOP=1 -d postgres \
        -c "DO \$\$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mendari_archive') \
            THEN CREATE ROLE mendari_archive LOGIN REPLICATION CONNECTION LIMIT 8; END IF; END \$\$" \
        -c "ALTER SYSTEM SET max_slot_wal_keep_size = '$ARCHIVE_LOG_KEPT'" \
        -c "SELECT pg_reload_conf()" >/dev/null
    ;;
archive-off)
    psql -Xq -v ON_ERROR_STOP=1 -d postgres \
        -c "SELECT pg_drop_replication_slot(slot_name) FROM pg_replication_slots \
            WHERE slot_name = 'mendari_archive'" \
        -c "DROP ROLE IF EXISTS mendari_archive" \
        -c "ALTER SYSTEM RESET max_slot_wal_keep_size" \
        -c "SELECT pg_reload_conf()" >/dev/null &&
        rm -f "$BACKUPS/.archive-proved" "$BACKUPS/.archive-problem" "$BACKUPS/.archive-gap" \
            "$ARCHIVE_STATUS"
    ;;
seed)
    case ${2:-} in
    mendari-*.dump) ;;
    *)
        say "a backup is named mendari-<time>.dump" >&2
        exit 2
        ;;
    esac
    # The new cluster's own database is empty until the copy, whole, takes its name.
    there=$(psql -XqAt -v ON_ERROR_STOP=1 -c "SELECT to_regclass('audit_events') IS NOT NULL") ||
        exit 1
    if [ "$there" != t ]; then
        psql -Xq -v ON_ERROR_STOP=1 -d postgres \
            -c 'DROP DATABASE IF EXISTS mendari_seed' -c 'CREATE DATABASE mendari_seed' &&
            pg_restore --no-owner --exit-on-error --dbname mendari_seed "$BACKUPS/$2" &&
            psql -Xq -v ON_ERROR_STOP=1 --single-transaction -d postgres \
                -c "ALTER DATABASE mendari RENAME TO mendari_empty" \
                -c "ALTER DATABASE mendari_seed RENAME TO mendari" || exit 1
    fi
    psql -Xq -v ON_ERROR_STOP=1 -d postgres -c 'DROP DATABASE IF EXISTS mendari_empty'
    ;;
*)
    say "usage: jobs.sh daily | once | log | backup | check-stopped ID | upgrade-backup ID [rollback] | forks | restore-into DB FILE | swap DB KEPT LIVE_ID STAGED_ID | drop DB | archive-on | archive-off | seed FILE" >&2
    exit 2
    ;;
esac
