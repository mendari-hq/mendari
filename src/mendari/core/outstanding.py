# SPDX-License-Identifier: Apache-2.0
"""What an operator reconciles before a retry-protocol cutover, or after a rollback's restore
(`mendari system outstanding`): ids and counts only, read and never written.

The install guide's crossing steps 2 to 4 (`docs/guides/install-at-your-site.md`) and the site
wrapper's advice (`deploy/site/mendari-site`, `retry_advice`) say what to reconcile; this lists
what there is of each, in one snapshot per store:

- **keys**: the idempotency keys not committed and not past their lifetime, counted by
  organization, route and state, each count split by whether its lease is still live in the
  database's time. Never a key's hash, its principal or its fingerprint.
- **effects**: each organization's online actions started more than `UNRESOLVED_AFTER` ago
  with no receipt, and released that long ago with no start (as `/api/system` lists them for
  one): decision ids and action names only. Cutover mode includes recent work and receipts
  whose outcome is still unknown.
  Neither mode uses the dashboard's sample of recent events.
- **jobs**: the evaluation jobs holding a claim, with their progress, whether the claim is a
  pause (no expiry) and whether its expiry has passed, judged by the engine's clock (`now`), as
  a job's slice judges it.
- **uploads**: the temporary uploads, those this release issues (UUID5, `upload_lease.issued`)
  apart from those an earlier release left (UUID4), each with its part count, whether it is
  within its lifetime (the database's time) and whether its consumption was committed. Only one
  within its lifetime and not consumed is outstanding: the others wait for the sweep, and are
  listed for information.
- **backends** (Postgres only): how many other connections named `mendari` are open on the same
  database: an observation at the time of reading, not proof that no writer is left. The
  command's own are named `CONNECTION_NAME` (`db.connections_named`), so are never counted; a
  store opened otherwise cannot tell its own from the others, and the figure is not given.

Nothing of a case, an input or an argument is read. A store an older or newer release made is
read as it is: the caller opens it read-only (`AuditStore(..., read_only=True)`).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime
from itertools import groupby
from operator import itemgetter
from typing import Any, Protocol

from mendari.core import upload_lease
from mendari.core.audit import AuditStore
from mendari.core.db import APPLICATION_NAME, Backend, db_now
from mendari.core.idempotency import IdempotencyKeys
from mendari.errors import MendariError

FORMAT = "mendari-outstanding/1"
_PAGE = 256
# What the stores this reads are opened under (`db.connections_named`): the connections named
# `APPLICATION_NAME`, every other connection of Mendari's, are then all another process's.
CONNECTION_NAME = "mendari-outstanding"
# What the backends' figure is, as the report says it.
OBSERVATION = (
    "an observation at the time of reading: other connections named mendari on this database "
    "(a writer that just exited, or one through a pooler, may not show)"
)
UNNAMED = (
    "this store was not opened as the command opens it, so its own connections cannot be told "
    "from the others"
)


class _Keyed(Protocol):
    """A store with idempotency keys: the engine's (`AuditStore`) or the registry's."""

    @property
    def _db(self) -> Backend: ...

    @property
    def idempotency(self) -> IdempotencyKeys: ...


def _keys(db: Any, keyed: _Keyed) -> list[dict[str, Any]]:
    table = keyed.idempotency.tables[0]
    now = keyed.idempotency._now
    rows = db.all(
        f"SELECT org, route, state, SUM(CASE WHEN lease_until > {now} THEN 1 ELSE 0 END) AS live, "
        f"SUM(CASE WHEN lease_until > {now} THEN 0 ELSE 1 END) AS lapsed FROM {table} "
        f"WHERE state <> 'committed' AND expires_at > {now} "
        "GROUP BY org, route, state ORDER BY org, route, state"
    )
    return [
        {
            "org": str(row["org"]),
            "route": str(row["route"]),
            "state": str(row["state"]),
            "live": int(row["live"]),
            "lapsed": int(row["lapsed"]),
        }
        for row in rows
    ]


def _action_events(db: Any) -> Iterator[dict[str, Any]]:
    """Use the (decision_id, seq) index and carry a decision across page boundaries."""
    from mendari.core import actions

    kinds = (actions.PROPOSED, actions.RESOLVED, actions.STARTED, actions.EFFECTED)
    marks = ", ".join("?" for _ in kinds)
    cursor: tuple[str, int] | None = None
    while True:
        after = "AND (e.decision_id, e.seq) > (?, ?)" if cursor else ""
        rows = db.all(
            "SELECT d.org, e.decision_id, e.seq, e.event, e.payload, e.created_at, e.writer "
            "FROM audit_events e LEFT JOIN decisions d ON d.id = e.decision_id "
            f"WHERE e.event IN ({marks}) {after} ORDER BY e.decision_id, e.seq LIMIT ?",
            (*kinds, *(cursor or ()), _PAGE),
        )
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError, RecursionError):
                raise MendariError("cannot read the outstanding action history") from None
            if (
                not row["org"]
                or not isinstance(payload, dict)
                or payload.get("org", row["org"]) != row["org"]
                or not isinstance(payload.get("action_id"), str)
                or not payload["action_id"]
            ):
                raise MendariError("incomplete outstanding action history")
            yield {**row, "payload": payload}
        if len(rows) < _PAGE:
            return
        cursor = (rows[-1]["decision_id"], rows[-1]["seq"])


def _history(group: Iterator[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fail closed if a missing proposal or mismatched receipt could hide outstanding work.

    The dashboard can see a partial history. Here all of one decision must be present, even
    when spread over several pages. Only a receipt for this start can settle it.
    """
    from mendari.core import actions

    starts: dict[str, str | None] = {}
    settled: set[str] = set()
    events = []
    for event in group:
        kind, payload = event["event"], event["payload"]
        action_id = payload["action_id"]
        start_id = payload.get("start_id")
        if kind == actions.PROPOSED and action_id not in starts:
            starts[action_id] = None
        elif kind == actions.RESOLVED and action_id in starts:
            pass
        elif (
            kind == actions.STARTED
            and action_id in starts
            and starts[action_id] is None
            and isinstance(start_id, str)
            and start_id
        ):
            starts[action_id] = start_id
        elif (
            kind == actions.EFFECTED
            and start_id is not None
            and starts.get(action_id) == start_id
            and action_id not in settled
            and payload.get("outcome") in actions.EFFECT_OUTCOMES
        ):
            if payload["outcome"] in actions.FINAL_OUTCOMES:
                settled.add(action_id)
        else:
            raise MendariError("incomplete outstanding action history")
        events.append(event)
    return events


def _effects(db: Any, now: datetime, *, cutover: bool) -> list[dict[str, Any]]:
    from mendari.core.audit._review import UNRESOLVED_AFTER, unresolved_actions

    before = None if cutover else (now - UNRESOLVED_AFTER).isoformat()
    listed: dict[str, dict[str, Any]] = {}
    for (org, decision), group in groupby(_action_events(db), itemgetter("org", "decision_id")):
        for category, item in unresolved_actions(decision, _history(group), before=before):
            record = listed.setdefault(org, {"org": org, "started": [], "unstarted": []})
            record.setdefault(category, []).append(_effect(item))
    return [listed[org] for org in sorted(listed)]


def _effect(item: dict[str, Any]) -> dict[str, Any]:
    return {"decision_id": str(item["decision_id"]), "action": item["name"]}


def _jobs(db: Any, now: datetime) -> list[dict[str, Any]]:
    rows = db.all(
        "SELECT id, org, state, done, total, claimed_until FROM store_jobs "
        "WHERE claim IS NOT NULL ORDER BY org, created_at, id"
    )
    listed = []
    for row in rows:
        until = row["claimed_until"]
        listed.append(
            {
                "org": str(row["org"]),
                "id": str(row["id"]),
                "state": str(row["state"]),
                "done": int(row["done"]),
                "total": int(row["total"]),
                "paused": until is None,
                "expired": until is not None and datetime.fromisoformat(str(until)) <= now,
            }
        )
    return listed


def _uploads(db: Any, store: AuditStore, keyed: bool) -> dict[str, list[dict[str, Any]]]:
    # Before keys existed no consumption was committed under one.
    consumed, params = (
        (
            "EXISTS (SELECT 1 FROM idempotency_keys k WHERE k.org = u.org "
            "AND k.principal = ? || u.id AND k.key_hash = ? AND k.state = 'committed')",
            (upload_lease._PREFIX, upload_lease._KEY),
        )
        if keyed
        else ("0", ())
    )
    rows = db.all(
        f"SELECT u.id, u.org, {upload_lease.lifetime(store)} AS live, "
        "(SELECT COUNT(*) FROM store_upload_parts p WHERE p.upload_id = u.id) AS parts, "
        f"{consumed} AS consumed FROM store_uploads u ORDER BY u.org, u.created_at, u.id",
        params,
    )
    issued: list[dict[str, Any]] = []
    earlier: list[dict[str, Any]] = []
    for row in rows:
        item: dict[str, Any] = {
            "org": str(row["org"]),
            "id": str(row["id"]),
            "parts": int(row["parts"]),
            "live": bool(row["live"]),
            "consumed": bool(row["consumed"]),
        }
        (issued if upload_lease.issued(item["id"]) else earlier).append(item)
    return {"issued": issued, "pre_cutover": earlier}


def _backends(db: Any, kind: str) -> dict[str, Any] | None:
    if kind != "postgres":
        return None
    row = db.one(
        "SELECT current_setting('application_name') AS name, (SELECT COUNT(*) FROM "
        "pg_stat_activity WHERE datname = current_database() AND application_name = ?) AS others",
        (APPLICATION_NAME,),
    )
    if row is None or row["name"] != CONNECTION_NAME:
        return {"others": None, "note": UNNAMED}
    return {"others": int(row["others"]), "note": OBSERVATION}


def _held(db: Any, kind: str) -> tuple[set[str], set[str]]:
    """The tables of the store's schema, and the columns of its chain's table: an older
    release's store lacks some, and what it lacks it holds nothing of."""
    if kind == "postgres":
        tables = db.all(
            "SELECT tablename AS name FROM pg_tables WHERE schemaname = current_schema()"
        )
        columns = db.all(
            "SELECT column_name AS name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'audit_events'"
        )
    else:
        tables = db.all("SELECT name FROM sqlite_master WHERE type = 'table'")
        columns = db.all("SELECT name FROM pragma_table_info('audit_events')")
    return {str(row["name"]) for row in tables}, {str(row["name"]) for row in columns}


def _engine(store: AuditStore, now: datetime, *, cutover: bool) -> dict[str, Any]:
    kind = store._db.kind
    with store._db.snapshot(long=True) as db:
        tables, chain = _held(db, kind)
        keyed = store.idempotency.tables[0] in tables
        stamp = db.one(f"SELECT {db_now(kind)} AS now")
        return {
            "read_at": None if stamp is None else str(stamp["now"]),
            "keys": _keys(db, store) if keyed else [],
            # Before the chain named its writer no action was ever started (ADR-0037, section 5).
            "effects": _effects(db, now, cutover=cutover) if "writer" in chain else [],
            "jobs": _jobs(db, now),
            "uploads": _uploads(db, store, keyed),
            "backends": _backends(db, kind),
        }


def _registry(registry: _Keyed) -> dict[str, Any]:
    kind = registry._db.kind
    with registry._db.snapshot(long=True) as db:
        tables, _ = _held(db, kind)
        stamp = db.one(f"SELECT {db_now(kind)} AS now")
        return {
            "read_at": None if stamp is None else str(stamp["now"]),
            "keys": _keys(db, registry) if registry.idempotency.tables[0] in tables else [],
            "backends": _backends(db, kind),
        }


def _waiting(upload: dict[str, Any]) -> bool:
    """Whether an upload may still be consumed: within its lifetime and not consumed. One past
    it, or consumed and left by a removal that failed, only waits for the sweep."""
    return bool(upload["live"]) and not upload["consumed"]


def empty(report: dict[str, Any]) -> bool:
    """Whether nothing is outstanding: no key, effect or claimed job in either store, and no
    upload that may still be consumed. The backends' figure is an observation, never counted
    here."""
    engine = report["engine"]
    registry = report["registry"] or {"keys": []}
    uploads = [*engine["uploads"]["issued"], *engine["uploads"]["pre_cutover"]]
    return not (
        engine["keys"]
        or engine["effects"]
        or engine["jobs"]
        or any(_waiting(upload) for upload in uploads)
        or registry["keys"]
    )


def inventory(
    store: AuditStore, registry: _Keyed | None = None, *, now: datetime, cutover: bool = False
) -> dict[str, Any]:
    """What is outstanding in the engine's store and, given one, the registry's: ids and counts
    only, read in one snapshot per store. `now` is the engine's clock
    (`clock.utc_now()`), by which effects and job claims are judged; keys and uploads are judged
    by the database's own time."""
    report: dict[str, Any] = {
        "format": FORMAT,
        "engine": _engine(store, now, cutover=cutover),
        "registry": None if registry is None else _registry(registry),
    }
    if cutover:
        report["effect_window"] = "all"
    report["outstanding"] = not empty(report)
    return report
