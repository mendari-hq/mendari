# SPDX-License-Identifier: Apache-2.0
"""An organization's administrative events: the chained events of the rows it owns, listed
a page at a time."""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from typing import Any

from mendari.core.audit._base import _Base
from mendari.core.audit._schema import (
    ADMINISTRATIVE_KINDS,
    DEPLOYMENT_KINDS,
    PERSON_KINDS,
    SUBJECT_TABLES,
)
from mendari.core.query import Page

# Every kind on no decision: what the administrative list reads without an organization.
OFF_DECISION_KINDS = (*ADMINISTRATIVE_KINDS, *sorted(PERSON_KINDS), *sorted(DEPLOYMENT_KINDS))


def _administrative(org: str | None, subject: str | None) -> tuple[str, str, list[Any]] | None:
    """What `administrative_events` reads (`FROM`, a `WHERE` condition and its parameters):
    for an organization, the events of each row it owns, one indexed lookup per row; for none,
    every event on no decision. None: `subject` names nothing here."""
    if org is None:
        kinds = ", ".join("?" for _ in OFF_DECISION_KINDS)
        where, params = f"e.event IN ({kinds})", list(OFF_DECISION_KINDS)
        if subject is not None:
            where, params = f"{where} AND e.decision_id = ?", [*params, subject]
        return "audit_events e", where, params
    prefix, _, row_id = (subject or "").partition(":")
    parts, params = [], []
    for name, (table, column, expression) in SUBJECT_TABLES.items():
        if subject is not None and name != prefix:
            continue
        one = f" AND {column} = ?" if subject is not None else ""
        parts.append(
            f"SELECT '{name}:' || {column} AS subject, {expression} AS org FROM {table} "
            f"WHERE {expression} = ?{one}"
        )
        params += [org, row_id] if subject is not None else [org]
    if not parts:
        return None
    union = " UNION ALL ".join(parts)
    return f"({union}) s JOIN audit_events e ON e.decision_id = s.subject", "1 = 1", params


class _AdministrativeEvents(_Base):
    # -- an organization's administrative events (LP-12g, ADR-0008) ----------------------------
    # The events of the rows an organization owns (`SUBJECT_TABLES`: its keys, clients,
    # approvals, holds, evaluation reports, record, memberships, invitations and requests to
    # join), attributed by the row, never by a range of chain ids. Without an organization (the
    # operator's command line), every event on no decision, the deployment's own included.

    def administrative_events(
        self,
        org: str | None,
        *,
        after: tuple[str, str] | None = None,
        kinds: Sequence[str] = (),
        subject: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 100,
        newest_first: bool = False,
        long: bool = False,
    ) -> Page:
        """One page of administrative events in chain order, each `{subject, event, payload,
        created_at, hash}`: never `seq` or `prev_hash`, as an event's place in the deployment's
        one chain is not the organization's. `after` is the `(subject, hash)` of the last item
        of the page before; one that is not an event of this list is a `ValueError`, the same
        whatever is wrong with it, so a cursor cannot ask about another organization's events.
        `kinds` and `subject` (a chain id: `key:<id>`) narrow the list; `since` / `until` bound
        `created_at` (the stored format). An event whose payload names another organization
        than its row's is left out (`verify` reports it). `newest_first` reverses the chain
        order: each page then holds the events before the cursor's in the chain, so a window's
        newest events come first however many it has (the dashboard's Activity tab). `long`: an
        export's page, a named long read (ADR-0029)."""
        if limit < 1:
            return Page()
        with self._db.session(exclusive=False, long=long) as db:
            listed = _administrative(org, subject)
            if listed is None:  # no such subject here
                if after is not None:
                    raise ValueError("not a cursor of this list")
                return Page()
            source, where, params = listed
            if after is not None:
                found = db.one(
                    f"SELECT e.seq FROM {source} WHERE {where} AND e.decision_id = ? "
                    "AND e.hash = ?",
                    (*params, *after),
                )
                if found is None:
                    raise ValueError("not a cursor of this list")
            # Past the cursor in the list's order: later in the chain, or earlier when newest
            # first (which starts at the chain's end).
            start = found["seq"] if after is not None else (None if newest_first else 0)
            clauses, values = [where], [*params]
            if start is not None:
                clauses.append("e.seq < ?" if newest_first else "e.seq > ?")
                values.append(start)
            if kinds:
                clauses.append(f"e.event IN ({', '.join('?' for _ in kinds)})")
                values += kinds
            for clause, value in (("e.created_at >= ?", since), ("e.created_at < ?", until)):
                if value is not None:
                    clauses.append(clause)
                    values.append(value)
            rows = db.all(
                "SELECT e.decision_id, e.event, e.payload, e.created_at, e.hash, "
                f"{'s.org' if org is not None else 'NULL'} AS org FROM {source} "
                f"WHERE {' AND '.join(clauses)} ORDER BY e.seq{' DESC' if newest_first else ''} "
                "LIMIT ?",
                (*values, limit + 1),
            )
        page = rows[:limit]
        items = []
        for row in page:
            payload = json.loads(row["payload"])
            named = isinstance(payload, dict) and "org" in payload
            if org is not None and named and payload["org"] != row["org"]:
                continue  # fail closed: not its row's organization's
            items.append(
                {
                    "subject": row["decision_id"],
                    "event": row["event"],
                    "payload": payload,
                    "created_at": row["created_at"],
                    "hash": row["hash"],
                }
            )
        more = len(rows) > limit
        return Page(
            rows=items,
            after=(str(page[-1]["decision_id"]), str(page[-1]["hash"])) if more else None,
        )

    def iter_administrative_events(
        self, org: str | None, **filters: Any
    ) -> Iterator[dict[str, Any]]:
        """Every event `administrative_events` lists, page by page (an export, each page a
        named long read)."""
        after: tuple[str, str] | None = None
        while True:
            page = self.administrative_events(org, after=after, limit=500, long=True, **filters)
            yield from page.rows
            if page.after is None:
                return
            after = page.after
