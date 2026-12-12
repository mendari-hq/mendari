# SPDX-License-Identifier: Apache-2.0
"""The log as the store reads and replaces it (ADR-0039): how far it is behind the chain
(`log_lag`, shown by health and alerted by the integrator's runner), and a new log of a new name on
a database restored from a backup (`reopen_log`, `mendari log reopen`). The integrator itself, which
makes the leaves and signs the heads, is `core/log/integrator.py`."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from mendari import log_format
from mendari.core import clock
from mendari.core.audit._chain import _Chain
from mendari.core.audit._schema import LOG_ALIVE, LOG_ORIGIN, LOG_ROOT
from mendari.core.db import Insert, PostgresBackend, Read, Session, _alone_keys, db_now
from mendari.errors import MendariError

# The events a lag counts, at most: past it, it says "at least".
LAG_COUNTED = 10_000
# The chain the reopening is chained under (`log.reopened`): no decision's.
LOG_CHAIN = "log"
# How far the log is behind, in one statement: the events past the last one a signed head covers
# (else past the bridge's), counted to `LAG_COUNTED`, the oldest's time, and the database's time
# now (`{now}`, `db_now`: the clock the chain is stamped with). Leaves follow the chain's order, so
# the newest event leaf under the newest head's size is the last covered.
LAG = (
    "SELECT COUNT(*) AS behind, MIN(created_at) AS oldest, {now} AS db_now FROM ("
    "SELECT e.created_at FROM audit_events e WHERE e.seq > COALESCE("
    "(SELECT l.seq FROM log_leaves l WHERE l.leaf < (SELECT MAX(h.size) FROM log_heads h) "
    "AND l.seq IS NOT NULL ORDER BY l.leaf DESC LIMIT 1), "
    "(SELECT b.seq FROM log_leaves b WHERE b.leaf = 0), 0) "
    f"ORDER BY e.seq LIMIT {LAG_COUNTED}) past"
)
# What a reopening reads first, under the chain's lock: the log's name, its leaves, its newest
# head's size, when an engine's integrator last said it ran, and the database's time now.
_OPENED = (
    "SELECT {now} AS db_now, (SELECT value FROM settings WHERE name = ?) AS origin, "
    "(SELECT COUNT(*) FROM log_leaves) AS leaves, "
    "(SELECT COALESCE(MAX(size), 0) FROM log_heads) AS signed, "
    "(SELECT value FROM settings WHERE name = ?) AS alive"
)
# How recent an integrator's word that it runs (`log.alive`, written once a minute) refuses a
# reopening: three of its minutes.
ALIVE_S = 180


def lag_of(row: Any) -> dict[str, int]:
    """What `LAG` read, as health shows it: the events no signed head covers (at most
    `LAG_COUNTED`), and the seconds since the oldest of them was chained (0: none), on the clock
    the chain is stamped with (`clock.chain_now`: the database's), never an engine's against it.
    An engine's clock away from the database's is the integrator's `log.clock`, where it
    matters: a head's time."""
    behind = int(row["behind"]) if row is not None else 0
    oldest = None if row is None else row["oldest"]
    if not behind or oldest is None:
        return {"behind": 0, "behind_s": 0}
    now = datetime.fromisoformat(clock.chain_now(str(row["db_now"])))
    since = now - datetime.fromisoformat(str(oldest))
    return {"behind": behind, "behind_s": max(0, int(since.total_seconds()))}


def _log_lag(db: Session) -> dict[str, int]:
    """How far the log is behind the chain (`lag_of`), read in `db`: every organization's events,
    the deployment's figure."""
    return lag_of(db.one(LAG.format(now=db_now(db.kind))))


class _Log(_Chain):
    def log_lag(self) -> dict[str, int]:
        """How far the log is behind the chain (`_log_lag`), in one read."""
        with self._db.snapshot() as db:
            return _log_lag(db)

    def log_alive(self) -> None:
        """That an engine's integrator runs, now (`log.alive`): written by its runner once a
        minute, outside the chain's lock, in a short transaction of its own. A reopening refuses
        while one is recent (`ALIVE_S`): an engine left running would go on serving the log it
        holds. Stamped on the database's clock (`clock.chain_now`), read in the transaction's
        opening, as a reopening compares it: never two machines' clocks against each other."""
        upsert = "ON CONFLICT (name) DO UPDATE SET value = excluded.value"
        now = Read(f"SELECT {db_now(self._db.kind)} AS now")
        with self._db.unchained([now]) as db:
            said = ((LOG_ALIVE, clock.chain_now(str(db.found[0][0]["now"]))),)
            db.commit_with([Insert("settings", ("name", "value"), said, upsert)], "")

    def reopen_log(self, origin: str, *, by: str, engines_stopped: bool = False) -> dict[str, Any]:
        """A log of the name `origin` on this database, in place of the one it holds: what a
        database restored from a backup taken after the log was opened needs, since every head the
        log signed past the backup names leaves the restore took away (ADR-0039, point 12).

        Refused while an engine's integrator said it ran in the last `ALIVE_S` seconds
        (`log.alive`), unless `engines_stopped` says every engine is stopped: one left running
        would go on holding the old log. In one exclusive session under the chain's lock (on
        Postgres also the log's own lock, tried and never waited for: a turn of an integrator
        under way refuses the reopening at once, which runs with the engines stopped): every
        row of the log is
        deleted (its leaves, tiles, heads and walk's checkpoint, and its first key, `log.root`),
        the new name is fixed, the bridge is put at the chain's last event, and `log.reopened` is
        chained, the new log's first event leaf: the name before, its leaves, its newest head's
        size, the new name, and who ran it. Nothing chained is changed. Refused for the name in
        force, and on a database whose log is not open. An integrator that held the old log
        refuses the new one (`log.untrusted`) until its process restarts."""
        origin = log_format.read_head(
            log_format.head_text(log_format.Head(origin, 1, bytes(32), 0)), log_format.ENGINE_LOG
        ).origin
        backend = self._db
        with backend.session(exclusive=True) as db:
            if isinstance(backend, PostgresBackend):
                held = db.one(
                    "SELECT pg_try_advisory_xact_lock(?::int, ?::int) AS held",
                    _alone_keys(backend.lock_key, "log"),
                )
                if held is None or not held["held"]:
                    raise MendariError(
                        "an integrator is writing the log now: stop every engine of this "
                        "database (and its scheduled integration), then run this again"
                    )
            found = db.one(_OPENED.format(now=db_now(db.kind)), (LOG_ORIGIN, LOG_ALIVE))
            if found is not None and not engines_stopped and _recent(found):
                raise MendariError(
                    "an engine's integrator ran in the last few minutes: stop every engine of "
                    "this database (and its scheduled integration) and run this again, or say "
                    "--engines-stopped once each is stopped"
                )
            previous = None if found is None else found["origin"]
            if previous is None or not found["leaves"]:
                raise MendariError(
                    "this database holds no log to replace: run `mendari migrate` first"
                )
            if previous == origin:
                raise MendariError(
                    f"the log is named {origin} already: a new log takes another name "
                    "(MENDARI_LOG_ORIGIN, or unset for one drawn anew)"
                )
            said = {
                "origin": origin,
                "previous": str(previous),
                "leaves": int(found["leaves"]),
                "signed": int(found["signed"]),
                "by": by,
            }
            _replaced(db, origin)
            self._append(db, LOG_CHAIN, "log.reopened", said)
        return said


def _recent(found: Any) -> bool:
    """Whether an integrator's word that it runs (`alive`) is within `ALIVE_S` of the database's
    time now (`db_now`, read with it: the clock it was stamped with), either way."""
    if found["alive"] is None:
        return False
    try:
        said = datetime.fromisoformat(str(found["alive"]))
    except ValueError:
        return False
    now = datetime.fromisoformat(clock.chain_now(str(found["db_now"])))
    return abs((now - said).total_seconds()) < ALIVE_S


def _replaced(db: Session, origin: str) -> None:
    """The log's rows gone, its new name fixed and its bridge at the chain's last event."""
    db.all("DELETE FROM log_leaves")
    db.all("DELETE FROM log_tiles")
    db.all("DELETE FROM log_heads")
    db.all("DELETE FROM log_walked")
    db.all("DELETE FROM settings WHERE name IN (?, ?)", (LOG_ORIGIN, LOG_ROOT))
    db.all("INSERT INTO settings (name, value) VALUES (?, ?)", (LOG_ORIGIN, origin))
    db.all("INSERT INTO log_leaves (leaf, seq) SELECT 0, COALESCE(MAX(seq), 0) FROM audit_events")
