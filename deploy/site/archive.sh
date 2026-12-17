#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
#
# The continuous archive of one machine's database (docker-compose.yml, services `archive` and
# `recover`), in the database's own image. Off until `./mendari-site archive on FOLDER`.
#
#   archive.sh run              archive for as long as it runs: the write-ahead log as it is
#                               written, a verified base backup a day, and what is too old dropped
#   archive.sh window           the times the archive can be restored to, one span a line
#   archive.sh stage TIME|latest   replay the archive to TIME (2026-12-16T14:03:00Z) or to its
#                               end, in this container alone, and leave it in /backups as a dump
#
# WHAT IT HOLDS. Everything the database holds: sealed inputs, the audit trail, accounts and
# password hashes. Not the keys in .env. Nothing here is encrypted by this script: the folder's
# disk is. An input erased in the database stays in the log and the bases from before the
# erasure until the base before it is dropped (KEEP_DAYS and about a day, or sooner by size), and
# a restore to a time before the erasure brings it back: it must be erased again, as after any
# restore. Its bytes also stay in the database's page until that page is written over (VACUUM
# does not clear them), and every base taken until then copies them: how long an erased input
# stays in the archive is not bounded by how long the archive is kept.
#
# THE FOLDER. `ARCHIVE` names the archive (its random id, also in .env): a folder without it is a
# disk that is not mounted, and nothing is written there. Each `gen-<time>-<database>` is one
# unbroken span of one database's log, and a break of any kind begins another:
#   wal/        the log's segments, as pg_receivewal writes them (the last one `.partial`)
#   base/<t>/   a base backup that ended at <t> (seconds), read back with pg_verifybackup
#   proved      "<time> <position>": every commit by <time> is in this folder, flushed
#
# WHY pg_receivewal, and no archive_command: it needs no setting of the server and no restart; it
# holds each commit a moment after it is made, not a segment later; and when the folder cannot be
# written, the server keeps at most max_slot_wal_keep_size for it and then goes on without. An
# archive_command that fails keeps the log until the database's own disk is full, and stops it.
#
# WHAT IT SAYS. /backups/.archive-proved (the time proved, once a base can be restored up to it) and /backups/.archive-problem (what is
# wrong, empty when nothing is) and /backups/.archive-gap (a span that broke, until a daily run has
# said it): the jobs read them every minute (jobs.sh), say it, and turn their container
# unhealthy. The engine knows nothing of the archive, and never waits for it.

set -u

ARCHIVE=${ARCHIVE:-/archive}
BACKUPS=${BACKUPS:-/backups}
KEEP_DAYS=${KEEP_DAYS:-14}
MAX_GB=${MAX_GB:-50}
BASE_EVERY=${BASE_EVERY:-86400}
TICK=${TICK:-5}
RETRY_BASE=${RETRY_BASE:-600}
WORK=${WORK:-/tmp/mendari-archive}
SLOT=mendari_archive
# The database's own network namespace (docker-compose.yml), where pg_hba.conf lets in this role
# alone with no password, and only to read the log, take a base and see its slot.
HOST=127.0.0.1
ROLE=mendari_archive
receiver=
base_pid=
stopping=

say() {
    printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

die() {
    say "FAILED: archive: $*" >&2
    exit 1
}

utc() {
    date -u -d "@$1" +%Y-%m-%dT%H:%M:%SZ
}

# put TEXT FILE: whole or not at all.
put() {
    printf '%s\n' "$1" >"$2.new" && mv -f "$2.new" "$2"
}

# trouble WORDS: what the jobs say every minute until `settled`.
trouble() {
    put "$*" "$BACKUPS/.archive-problem"
    say "FAILED: archive: $*" >&2
}

settled() {
    [ ! -s "$BACKUPS/.archive-problem" ] || say "archive: put right"
    : >"$BACKUPS/.archive-problem"
}

# gap WORDS: this span of the log is broken after what it proved. Kept for the daily jobs, which
# say it and fail by it even when a new span is whole by then.
gap() {
    until=$(proved_of "$gen")
    [ "$until" != 0 ] || return 0
    broken="A GAP after $(utc "$until"): $1. No time from then to the next base backup can be restored to"
    put "$broken" "$BACKUPS/.archive-gap"
    say "FAILED: archive: $broken" >&2
}

give_up() {
    trouble "$*"
    exit 1
}

ask() {
    psql -XAtq -v ON_ERROR_STOP=1 -h "$HOST" -U "$ROLE" -d postgres -w -c "$1"
}

marked() {
    [ -n "${SITE_ARCHIVE_ID:-}" ] &&
        [ "$(cat "$ARCHIVE/ARCHIVE" 2>/dev/null)" = "mendari.site-archive/1 $SITE_ARCHIVE_ID" ]
}

# proved_of GENERATION: the seconds its `proved` names, 0 when it has none.
proved_of() {
    read -r when _ 2>/dev/null <"$1/proved" || when=0
    case $when in '' | *[!0-9]*) when=0 ;; esac
    printf '%s\n' "$when"
}

# bases_of GENERATION: the times its whole bases ended, oldest first.
bases_of() {
    for found in "$1"/base/[0-9]*; do
        [ -f "$found/backup_manifest" ] && printf '%s\n' "${found##*/}"
    done | sort -n
}

# generations: every one, oldest first.
generations() {
    for found in "$ARCHIVE"/gen-*; do
        [ -d "$found" ] && printf '%s\n' "$found"
    done | sort
}

# -- archiving ------------------------------------------------------------------------------------

new_generation() {
    ask "SELECT pg_drop_replication_slot('$SLOT') FROM pg_replication_slots \
        WHERE slot_name = '$SLOT'" >/dev/null || give_up "the old slot could not be dropped"
    name=gen-$(date -u +%s)-$system
    if ! mkdir -p "$ARCHIVE/$name/wal" "$ARCHIVE/$name/base" || ! put "$name" "$ARCHIVE/current"; then
        give_up "the folder cannot be written"
    fi
    # Only then the slot: cut in between, the next run finds none and begins another generation.
    pg_receivewal -h "$HOST" -U "$ROLE" -w --slot "$SLOT" --create-slot ||
        give_up "the database gave no replication slot"
    gen=$ARCHIVE/$name
    say "archive: $name begun"
}

choose_generation() {
    system=$(psql -XAtq -h "$HOST" -U "$ROLE" -w "dbname=postgres replication=true" \
        -c IDENTIFY_SYSTEM | cut -d'|' -f1)
    case $system in '' | *[!0-9]*) give_up "the database does not answer" ;; esac
    name=$(cat "$ARCHIVE/current" 2>/dev/null || true)
    case $name in
    gen-*-"$system") ;;
    gen-*)
        # Another database's, however long ago it was last proved: another machine's archive in
        # the same folder, or a database that took the archived one's place. Never written
        # beside, nor gone on from, or `recover` would restore it in place of the one archived.
        # The two that end a span on purpose remove `current`: a recovery of a database that was
        # lost, and `archive off`.
        give_up "this folder archives another database ($name), not this one ($system). If this one took its place on purpose, ./mendari-site archive off, then archive on in another folder. If the archived one was lost, ./mendari-site recover"
        ;;
    esac
    state=$(ask "SELECT coalesce(wal_status, 'new') FROM pg_replication_slots \
        WHERE slot_name = '$SLOT'") || give_up "the database does not answer"
    gen=$ARCHIVE/$name
    case $name:$state in
    gen-*-"$system":reserved | gen-*-"$system":extended | gen-*-"$system":unreserved | \
        gen-*-"$system":new)
        [ ! -d "$gen/wal" ] || return 0
        ;;
    gen-*-"$system":*)
        gap "the database went on without the archive"
        ;;
    esac
    new_generation
}

# The log received in the background, its words in $WORK/receiver.
receive() {
    pg_receivewal -h "$HOST" -U "$ROLE" -w --slot "$SLOT" -D "$gen/wal" \
        --synchronous --no-loop --status-interval=5 2>"$WORK/receiver" &
    receiver=$!
}

# One proof in two steps, a tick apart: where the log was, then that the slot (which moves only
# when the folder has flushed) is past it.
prove() {
    if [ -n "$target" ]; then
        past=$(ask "SELECT restart_lsn >= '$target' FROM pg_replication_slots \
            WHERE slot_name = '$SLOT'") || return 1
        [ "$past" = t ] || return 0
        put "$asked $target" "$gen/proved" || return 1
        held=yes
        # Nothing can be restored from a log with no base before it, so nothing is said to be.
        [ -z "$(bases_of "$gen")" ] || put "$asked" "$BACKUPS/.archive-proved" || return 1
    fi
    asked=$(date +%s)
    target=$(ask 'SELECT pg_current_wal_insert_lsn()') || return 1
}

# A base backup, kept only once read back with the log it needs. In the background.
take_base() {
    partial=$gen/base/.partial
    rm -rf "$partial"
    pg_basebackup -h "$HOST" -U "$ROLE" -w -D "$partial" --format=plain --wal-method=none \
        --checkpoint="$1" --manifest-checksums=SHA256 2>"$WORK/base" || return 1
    ended=$(date +%s)
    tries=0
    # The segment its end is in closes a moment after it.
    until pg_verifybackup --quiet --wal-directory="$gen/wal" "$partial" 2>"$WORK/verify"; do
        tries=$((tries + 1))
        [ "$tries" -lt 12 ] || return 1
        sleep 5
    done
    mv "$partial" "$gen/base/$ended" && sync
}

bases() {
    if [ -n "$base_pid" ]; then
        kill -0 "$base_pid" 2>/dev/null && return
        if wait "$base_pid"; then
            say "archive: base backup taken and read back"
            base_wrong=
        else
            base_wrong="a base backup was not taken or not read back: $(tail -n 1 "$WORK/base" "$WORK/verify" 2>/dev/null | grep -v '^==>' | tr '\n' ' ')"
            base_next=$(($(date +%s) + RETRY_BASE))
        fi
        base_pid=
        prune
        return
    fi
    now=$(date +%s)
    newest=$(bases_of "$gen" | tail -n 1)
    if [ "$now" -ge "$base_next" ] && { [ -n "$crowded" ] || [ -z "$newest" ] ||
        [ $((now - newest)) -ge "$BASE_EVERY" ]; }; then
        crowded=
        speed=spread
        [ -n "$newest" ] || speed=fast
        # Not before the receiver holds the log: a base needs what follows its start.
        [ -n "$held" ] || return
        take_base "$speed" &
        base_pid=$!
    fi
}

size_kb() {
    du -sk "$1" 2>/dev/null | cut -f1
}

# What is past its days, then what is over its size, oldest first; never the newest base, nor
# any log after it: an archive that cannot fit that says so.
prune() {
    size_wrong=
    now=$(date +%s)
    limit=$((MAX_GB * 1024 * 1024))
    newest=$(bases_of "$gen" | tail -n 1)
    [ -n "$newest" ] || return 0
    for old in $(generations); do
        [ "$old" != "$gen" ] || continue
        if [ $((now - $(proved_of "$old"))) -gt $((KEEP_DAYS * 86400)) ] ||
            [ "$(size_kb "$ARCHIVE")" -gt "$limit" ]; then
            rm -rf "$old"
            say "archive: dropped ${old##*/}"
        fi
    done
    while :; do
        oldest=$(bases_of "$gen" | head -n 1)
        next=$(bases_of "$gen" | sed -n 2p)
        [ -n "$next" ] || break
        # A base is needed for the times up to the next one's end.
        [ $((now - next)) -gt $((KEEP_DAYS * 86400)) ] ||
            [ "$(size_kb "$ARCHIVE")" -gt "$limit" ] || break
        rm -rf "${gen:?}/base/$oldest"
        say "archive: dropped the base of $(utc "$oldest")"
    done
    first=$(sed -n 's/^START WAL LOCATION: .*(file \([0-9A-F]*\)).*/\1/p' \
        "$gen/base/$(bases_of "$gen" | head -n 1)/backup_label")
    [ -z "$first" ] || pg_archivecleanup "$gen/wal" "$first"
    if [ "$(size_kb "$ARCHIVE")" -gt "$limit" ]; then
        if [ "$(size_kb "$gen/wal")" -gt "$(size_kb "$gen/base/$newest")" ]; then
            crowded=yes # a new base lets the log before it go
        else
            size_wrong="the folder is over its $MAX_GB GB with one base: give it more room with ./mendari-site archive on FOLDER --max-gb N"
        fi
    fi
}

end_run() {
    stopping=yes
}

run() {
    umask 077
    mkdir -p "$WORK"
    marked || give_up "the archive's folder is not the one that was turned on (is its disk mounted?): nothing was written"
    choose_generation
    crowded=
    trap end_run TERM INT
    trap 'crowded=yes' USR1 # a base backup now
    target=
    asked=
    held=
    base_next=0
    base_wrong=
    size_wrong=
    pruned=0
    receive
    while [ -z "$stopping" ]; do
        sleep "$TICK" &
        wait $! || true
        # Both of the folder's: a disk gone, or another database's archiver that took it over.
        marked && [ "$(cat "$ARCHIVE/current" 2>/dev/null)" = "${gen##*/}" ] || {
            kill "$receiver" 2>/dev/null
            give_up "the archive's folder is no longer this database's"
        }
        if ! kill -0 "$receiver" 2>/dev/null; then
            why=$(tail -n 1 "$WORK/receiver")
            # Docker starts this again, in the database container's network as it is now.
            case $why in
            *'already been removed'*)
                gap "$why"
                rm -f "$ARCHIVE/current"
                ;;
            esac
            [ -z "$stopping" ] || break
            give_up "the log is no longer received: $why"
        fi
        prove || say "archive: the database did not answer" >&2
        bases
        if [ $(($(date +%s) - pruned)) -ge 3600 ]; then
            pruned=$(date +%s)
            prune
        fi
        if [ -n "$base_wrong$size_wrong" ]; then
            [ "$(cat "$BACKUPS/.archive-problem" 2>/dev/null)" = "$base_wrong$size_wrong" ] ||
                trouble "$base_wrong$size_wrong"
        elif [ -n "$held" ]; then
            settled
        fi
    done
    prove || true
    kill "$receiver" ${base_pid:+"$base_pid"} 2>/dev/null
    wait "$receiver" 2>/dev/null || true
    say "archive: stopped"
}

# -- reading it back ------------------------------------------------------------------------------

window() {
    marked || die "the archive's folder is not the one that was turned on (is its disk mounted?)"
    for found in $(generations); do
        first=$(bases_of "$found" | head -n 1)
        last=$(proved_of "$found")
        [ -z "$first" ] || [ "$last" -lt "$first" ] ||
            printf '%s %s\n' "$(utc "$first")" "$(utc "$last")"
    done
}

# As the database's own user where this container is root: the server refuses to run as root.
as_server() {
    if [ "$(id -u)" = 0 ]; then
        gosu postgres "$@"
    else
        "$@"
    fi
}

recovered_ask() {
    psql -XAtq -v ON_ERROR_STOP=1 -h "$WORK/socket" -U mendari -d mendari -w -c "$1"
}

# replay [SETTING]: the server on the copy until it has replayed to its target and opened for
# writing. 2: the log ended before the target.
replay() {
    : >"$WORK/log"
    as_server postgres -D "$data" -c listen_addresses= -c unix_socket_directories="$WORK/socket" \
        -c archive_mode=off -c hba_file="$WORK/hba" -c log_min_error_statement=panic \
        -c log_statement=none -c recovery_target_timeline=current \
        -c recovery_target_action=promote \
        -c restore_command="cp '$wal/%f' '%p' 2>/dev/null || cp '$wal/%f.partial' '%p' 2>/dev/null" \
        ${1:+-c "$1"} >>"$WORK/log" 2>&1 &
    server=$!
    until [ "$(recovered_ask 'SELECT pg_is_in_recovery()' 2>/dev/null)" = f ]; do
        if ! kill -0 "$server" 2>/dev/null; then
            grep -q 'recovery ended before configured recovery target was reached' "$WORK/log" &&
                return 2
            tail -n 20 "$WORK/log" >&2
            die "the archive could not be replayed"
        fi
        sleep 1
    done
}

# whole POSITION: the replayed log reaches POSITION, which the archive proved it held. A record
# that ends with its page is followed by the next page's header, which the position counts.
whole() {
    reached=$(as_server sh -c 'cut -f2 "$1"' sh "$(as_server sh -c \
        'ls "$1"/pg_wal/*.history | tail -n 1' sh "$data")")
    [ "$(recovered_ask "SELECT '$reached'::pg_lsn + CASE \
        WHEN ('$reached'::pg_lsn - '0/0') % 16777216 = 0 THEN 40 \
        WHEN ('$reached'::pg_lsn - '0/0') % 8192 = 0 THEN 24 ELSE 0 END >= '$1'::pg_lsn")" = t ]
}

stage() {
    umask 077
    marked || die "the archive's folder is not the one that was turned on (is its disk mounted?)"
    gen=
    if [ "$1" = latest ]; then
        for found in $(generations); do
            last=$found
            if [ -n "$(bases_of "$found")" ] && [ "$(proved_of "$found")" -gt 0 ]; then
                gen=$found
            fi
        done
        [ -n "$gen" ] || die "the archive holds no whole base backup yet"
        cut=$(proved_of "$gen")
        base=$(bases_of "$gen" | tail -n 1)
        [ "$gen" = "$last" ] ||
            say "archive: A GAP: what was archived after $(utc "$cut") has no base backup and cannot be restored" >&2
    else
        printf '%s\n' "$1" | grep -Eq '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$' &&
            cut=$(date -u -d "$(printf '%s' "$1" | tr T ' ' | tr -d Z)" +%s) &&
            [ "$(utc "$cut")" = "$1" ] ||
            die "name a time in UTC, as 2026-12-16T14:03:00Z"
        base=
        for found in $(generations); do
            [ "$(proved_of "$found")" -ge "$cut" ] || continue
            for one in $(bases_of "$found"); do
                [ "$one" -gt "$cut" ] || { base=$one && gen=$found; }
            done
        done
        [ -n "$base" ] || die "the archive cannot be restored to $1. It can be, to:
$(window | sed 's/ / to /')"
    fi
    read -r _ position <"$gen/proved"
    say "archive: the base of $(utc "$base"), read back" >&2
    pg_verifybackup --quiet --no-parse-wal "$gen/base/$base" >&2 ||
        die "the base of $(utc "$base") is damaged: name a time before it"
    rm -rf "$WORK"
    mkdir -p "$WORK"
    data=$WORK/data
    wal=$gen/wal
    cp -R "$gen/base/$base" "$data" || die "no room for a copy of the base"
    printf 'local all all trust\n' >"$WORK/hba"
    : >"$data/recovery.signal"
    mkdir "$WORK/socket"
    chmod 700 "$data"
    chmod 755 "$WORK/socket"
    if [ "$(id -u)" = 0 ]; then
        # The server's user reads nothing of root's: it is given the log after the base.
        wal=$WORK/wal
        mkdir "$wal"
        start=$(sed -n 's/^START WAL LOCATION: .*(file \([0-9A-F]*\)).*/\1/p' "$data/backup_label")
        for found in "$gen"/wal/*; do
            [ "$(printf '%s\n%s\n' "$start" "${found##*/}" | sort | head -n 1)" != "$start" ] ||
                cp "$found" "$wal/" || die "no room for a copy of the log"
        done
        # The folder itself stays root's, who writes the server's output in it.
        chmod 755 "$WORK" && chmod 644 "$WORK/hba"
        chown -R postgres:postgres "$data" "$wal" "$WORK/socket"
    fi
    say "archive: replaying to $1" >&2
    if [ "$1" = latest ]; then
        replay
        whole "$position" || die "the archive is damaged: its log ends before $(utc "$cut"), which it held whole. Name an earlier time"
    else
        replay "recovery_target_time=$(printf '%s' "$1" | tr T ' ' | tr -d Z)+00"
        if [ $? = 2 ]; then
            # Nothing was committed after that time, or the log is cut short before it.
            replay
            whole "$position" || die "the archive is damaged: its log ends before $1. Name an earlier time"
        fi
    fi
    # Named by its cut, which a restore takes as the time to list later work from: earlier by a
    # second where the name is taken, and never later.
    name_at=$cut
    until kept=mendari-$(date -u -d "@$name_at" +%Y%m%dT%H%M%SZ).dump && [ ! -e "$BACKUPS/$kept" ]; do
        name_at=$((name_at - 1))
    done
    dumped=$(mktemp "$BACKUPS/.mendari-archive.XXXXXX") || die "backups/ cannot be written"
    if ! pg_dump -h "$WORK/socket" -U mendari -d mendari --format=custom --file "$dumped" ||
        ! pg_restore --exit-on-error --file=/dev/null "$dumped" || ! sync ||
        ! ln "$dumped" "$BACKUPS/$kept"; then
        rm -f "$dumped"
        die "the recovered database could not be written to backups/"
    fi
    rm -f "$dumped"
    as_server pg_ctl -D "$data" -m fast -w stop >/dev/null || say "archive: the copy did not stop" >&2
    say "archive: $(utc "$cut") is backups/$kept" >&2
    printf 'site-archive/1 %s %s\n' "$kept" "$cut"
}

case ${1:-run} in
run) run ;;
window) window ;;
stage)
    [ $# = 2 ] || die "name a time, or latest"
    stage "$2"
    ;;
*)
    say "usage: archive.sh run | window | stage TIME|latest" >&2
    exit 2
    ;;
esac
