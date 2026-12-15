# SPDX-License-Identifier: Apache-2.0
"""The registry's public statements (log spec §10.6).

A submission, a recall and a deletion each own one immutable row. Public statements
bind those rows by hash and never supply row evidence to the registry's verifier.
At the opening and at approval, check both directions: a row without its original
event must not gain a statement, and a missing withdrawal must not go unnoticed.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from mendari import log_format
from mendari.core.audit import GENESIS, _canonical, _chain_hash
from mendari.core.db import Session, db_now
from mendari.errors import HubError
from mendari.hub.opening import Found, Opening

NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}\Z")
VERSION = re.compile(r"^(?=.{1,64}\Z)[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?\Z")
_SHA = re.compile(r"[0-9a-f]{64}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
Cause = Literal["delete", "yank"]
Row = Mapping[str, Any]
Key = tuple[str, str, str]


def row_sha(row: Row) -> str:
    """A whole row as the registry's chain holds it."""
    return hashlib.sha256(_canonical(dict(row)).encode()).hexdigest()


def valid(namespace: str, name: str, version: str) -> bool:
    return bool(NAME.match(namespace) and NAME.match(name) and VERSION.match(version))


def require_version(namespace: str, name: str, version: str) -> None:
    if not valid(namespace, name, version):
        raise HubError("not an agent name and version")


def check_event(kind: str, subject: str, payload: Row, stored: Row | None) -> None:
    """Hold every version subject to the grammar, including an evaluation superseded
    (subject alone) and a site's ticket (site subject, version in the payload or row)."""
    # Private site evidence belongs to the registry's own stream. The field
    # "agent" would put the reporting site's identity in the publisher stream (§4).
    site = kind in ("site.ticket_issued", "report.shared")
    if site and log_format.stream_key(log_format.REGISTRY_LOG, dict(payload), subject):
        raise HubError("a site's version evidence must stay in the registry stream")
    if kind.startswith(("agent.", "evaluation.")) or kind == "report.shared":
        agent, _, version = subject.partition("@")
        namespace, _, name = agent.partition("/")
        require_version(namespace, name, version)
        if (kind != "evaluation.superseded" or "agent" in payload or "version" in payload) and (
            payload.get("site_agent" if site else "agent") != agent
            or payload.get("version") != version
        ):
            raise HubError("the event names another agent or version")
    elif kind == "site.ticket_issued":
        ticket_agent, ticket_version = payload.get("site_agent"), payload.get("version")
        if not isinstance(ticket_agent, str) or not isinstance(ticket_version, str):
            raise HubError("a ticket must name an agent and version")
        namespace, _, name = ticket_agent.partition("/")
        version = ticket_version
        require_version(namespace, name, version)
    elif stored is not None and "version" in stored:
        require_version(*_key(stored))
        return
    else:
        return
    if stored is not None and _key(stored) != (namespace, name, version):
        raise HubError("the row names another agent or version")
    if kind in ("agent.published", "agent.yanked"):
        expected = {"agent", "version", "source_sha256"}
        if kind == "agent.published":
            expected.update(("archive_sha256", "digest"))
        else:
            expected.add("cause")
        if (
            set(payload) != expected
            or not all(isinstance(v, str) for v in payload.values())
            or not _SHA.fullmatch(payload["source_sha256"])
        ):
            raise HubError("invalid public version statement")
        if kind == "agent.published" and (
            not _SHA.fullmatch(payload["archive_sha256"])
            or not _DIGEST.fullmatch(payload["digest"])
        ):
            raise HubError("invalid version digest or archive hash")
        if kind == "agent.yanked" and payload["cause"] not in ("delete", "yank"):
            raise HubError("invalid version withdrawal")


@dataclass(frozen=True)
class Statement:
    kind: Literal["agent.published", "agent.yanked"]
    subject: str
    payload: dict[str, str]


def _key(row: Row) -> Key:
    return row["namespace"], row["name"], row["version"]


def _subject(key: Key) -> str:
    namespace, name, version = key
    return f"{namespace}/{name}@{version}"


def publication(row: Row, digest: str) -> Statement:
    namespace, name, version = key = _key(row)
    return Statement(
        "agent.published",
        _subject(key),
        {
            "agent": f"{namespace}/{name}",
            "version": version,
            "digest": digest,
            "archive_sha256": row["archive_sha256"],
            "source_sha256": row_sha(row),
        },
    )


def withdrawal(row: Row, cause: Cause) -> Statement:
    namespace, name, version = key = _key(row)
    return Statement(
        "agent.yanked",
        _subject(key),
        {
            "agent": f"{namespace}/{name}",
            "version": version,
            "cause": cause,
            "source_sha256": row_sha(row),
        },
    )


# Before the bridge the old publication and recall kinds carried the private records.
# Afterwards those names belong exclusively to public statements.
_BEFORE = {"agent.published": "versions", "agent.yanked": "yanks", "agent.deleted": "deletions"}
_AFTER = {"agent.submitted": "versions", "agent.recalled": "yanks", "agent.deleted": "deletions"}
_CLAIMS = {
    "namespace.claimed": "pending",
    "namespace.approved": "approved",
    "namespace.refused": "refused",
}
_TABLES = ("versions", "yanks", "deletions", "claims", "events")


def _mismatch() -> HubError:
    return HubError(
        "the registry cannot attest a version: its original chained records and rows do not "
        "agree. Check the database with `mendari registry verify`",
        409,
    )


def _object(text: str) -> dict[str, Any]:
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        raise _mismatch() from None
    if not isinstance(value, dict):
        raise _mismatch()
    return value


# What a public statement repeats of the original event: a withdrawal the first two.
_SAID = ("agent", "version", "archive_sha256", "digest")


@dataclass
class Evidence:
    """Check public statements as the ordinary registry verifier walks the chain. Only
    the original event supplies row evidence. Its public statement cannot replace it,
    even on a rehashed chain, or by changing the unhashed writer column."""

    bridge: int | None
    # Of each original event, what a public statement repeats of it (`_SAID`) and its row's hash.
    sources: dict[tuple[str, str], tuple[Any, ...]] = field(default_factory=dict)
    # The public statements, less those `listed` has matched to their version.
    statements: set[tuple[str, str]] = field(default_factory=set)
    hidden: set[str] = field(default_factory=set)
    deleted: set[Key] = field(default_factory=set)
    withdrawn: set[Key] = field(default_factory=set)

    def payload(self, event: Row) -> Row:
        payload = _object(event["payload"])
        if self.bridge is None:  # older store, with no log yet
            return payload
        kind, subject = event["event"], event["subject"]
        before = event["seq"] <= self.bridge
        if not before and kind in ("site.ticket_issued", "report.shared"):
            check_event(kind, subject, payload, None)
        table = (_BEFORE if before else _AFTER).get(kind)
        if table is not None:
            written = payload.get("row")
            if (
                not isinstance(written, dict)
                or written.get("kind") != table
                or written.get("key") != subject
                or not isinstance(written.get("sha256"), str)
                or (table, subject) in self.sources
            ):
                raise _mismatch()
            self.sources[table, subject] = (*(payload.get(k) for k in _SAID), written["sha256"])
        elif not before and kind in ("agent.published", "agent.yanked"):
            check_event(kind, subject, payload, None)
            if (kind, subject) in self.statements:
                raise _mismatch()
            self.statements.add((kind, subject))
            same: tuple[str, ...] = _SAID[:2]
            if kind == "agent.published":
                table = "versions"
                same = _SAID
            elif ("yanks", subject) in self.sources:
                table = "yanks"
                if payload["cause"] != "yank":
                    raise _mismatch()
            else:
                table = "deletions"
                if payload["cause"] != "delete":
                    raise _mismatch()
            original = self.sources.get((table, subject))
            if (
                original is None
                or original[: len(same)] != tuple(payload[k] for k in same)
                or original[-1] != payload["source_sha256"]
            ):
                raise _mismatch()
        return payload

    def source(self, kind: str, row: Row) -> None:
        """Keep what `listed` asks of a claim's, a deletion's or a recall's row."""
        if kind == "claims":
            if row["status"] != "approved":
                self.hidden.add(row["namespace"])
        elif kind in ("deletions", "yanks"):
            key = _key(row)
            self.withdrawn.add(key)
            if kind == "deletions":
                self.deleted.add(key)

    def listed(self, row: Row) -> bool:
        """Whether a version's row has its public counterparts, and only while listed, once
        every claim, deletion and recall was given to `source`. They are then taken from
        `statements`: after the last version (`complete`), one left has no row.

        A deleted version can have been public before it was deleted or never listed
        at all before the opening. Its withdrawal is mandatory in either case.
        """
        key = _key(row)
        if self.bridge is None or key[0] in self.hidden:
            return True
        deleted = key in self.deleted
        if not valid(*key):
            return deleted
        name = _subject(key)
        publication = ("agent.published", name)
        if not deleted and publication not in self.statements:
            return False
        self.statements.discard(publication)
        if key in self.withdrawn:
            withdrawal = ("agent.yanked", name)
            if withdrawal not in self.statements:
                return False
            self.statements.remove(withdrawal)
        return True

    def complete(self) -> bool:
        """Whether `listed` took every public statement."""
        return not self.statements


def withdrawals_match(db: Session, observed: set[str]) -> bool:
    """Independently compare the walked public set with the listed source rows.

    Read the two kinds and claim status in one statement, even on READ COMMITTED.
    Historical tombstones can cover versions the current grammar cannot name.
    """
    rows = db.all(
        "WITH withdrawals AS ("
        "SELECT namespace, name, version FROM hub_yanks UNION "
        "SELECT namespace, name, version FROM hub_deletions) "
        "SELECT w.namespace, w.name, w.version FROM withdrawals w "
        "WHERE NOT EXISTS (SELECT 1 FROM hub_claims c "
        "WHERE c.namespace = w.namespace AND c.status <> 'approved')"
    )
    return {_subject(_key(row)) for row in rows if valid(*_key(row))} == observed


def _check_row(payload: Row, kind: str, key: str, row: Row) -> None:
    if payload.get("row") != {"kind": kind, "key": key, "sha256": row_sha(row)}:
        raise _mismatch()


def _check_version(kind: str, row: Row, payload: Row, version: Row, metadata: Row) -> None:
    """Check identifying fields independently of the chained hash of the complete row."""
    key = _key(row)
    _check_row(payload, kind, _subject(key), row)
    digest = metadata.get("digest")
    if (
        not isinstance(digest, str)
        or not _DIGEST.fullmatch(digest)
        or not _SHA.fullmatch(version["archive_sha256"])
    ):
        raise _mismatch()
    expected = {
        "agent": f"{key[0]}/{key[1]}",
        "version": key[2],
        "archive_sha256": version["archive_sha256"],
    }
    if kind == "deletions":
        expected.update(reason=row["reason"], by=row["deleted_by"])
    else:
        expected["digest"] = digest
        if kind == "versions":
            expected["key_id"] = metadata.get("key_id")
        else:
            record = _object(row["record"])
            if any(record.get(k) != v for k, v in expected.items()):
                raise _mismatch()
            for field in ("key_id", "reason", "severity", "signer"):
                expected[field] = record.get(field)
    if any(not isinstance(v, str) or payload.get(k) != v for k, v in expected.items()):
        raise _mismatch()


def _originals(
    events: list[dict[str, Any]], claims: dict[str, dict[str, Any]], *, approving: bool
) -> dict[tuple[str, str], dict[str, Any]]:
    """The original payloads by kind of row and subject, after checking the links,
    event kinds, and whether each version was actually listed at submission."""
    # Recompute the old chain in full at migration. At approval the opening reads just
    # this namespace's original events, with both neighbouring hashes by sequence.
    evidence: dict[tuple[str, str], dict[str, Any]] = {}
    status: dict[str, str] = {}
    previous = GENESIS
    for event in events:
        subject, kind, body = event["subject"], event["event"], event["payload"]
        if approving:
            if not isinstance(event["bridge"], int) or event["bridge"] < 0:
                raise _mismatch()
            previous = event["previous"] or GENESIS
            if event["following"] is not None and event["following"] != event["hash"]:
                raise _mismatch()
        if (
            previous != event["prev_hash"]
            or _chain_hash(previous, subject, kind, body, event["created_at"]) != event["hash"]
        ):
            raise _mismatch()
        previous = event["hash"]
        payload = _object(body)
        if kind in _CLAIMS:
            namespace = payload.get("namespace")
            if (
                not isinstance(namespace, str)
                or subject != f"namespace:{namespace}"
                or namespace not in claims
                or claims[namespace]["org"] != payload.get("org")
                or status.get(namespace) != (None if kind == "namespace.claimed" else "pending")
            ):
                raise _mismatch()
            status[namespace] = _CLAIMS[kind]
            evidence["claims", namespace] = payload
            continue
        before = not approving or event["seq"] <= event["bridge"]
        table = (_BEFORE if before else _AFTER).get(kind)
        if table is None:
            # A different event kind cannot certify one of these private rows.
            held = payload.get("row")
            if (
                kind in _BEFORE
                or kind in _AFTER
                or (isinstance(held, dict) and held.get("kind") in _TABLES)
            ):
                raise _mismatch()
            continue
        if (table, subject) in evidence:
            raise _mismatch()
        if table == "versions":
            namespace = subject.partition("/")[0]
            claim = claims.get(namespace)
            if (
                "org" not in payload
                or payload["org"] != (None if claim is None else claim["org"])
                or payload.get("listed") is not (status.get(namespace, "approved") == "approved")
            ):
                raise _mismatch()
        elif ("versions", subject) not in evidence:
            raise _mismatch()
        evidence[table, subject] = payload

    for namespace, claim in claims.items():
        if status.get(namespace) != claim["status"]:
            raise _mismatch()
        _check_row(evidence.pop(("claims", namespace)), "claims", namespace, claim)
    return evidence


def _statements(rows: dict[str, list[dict[str, Any]]], *, approving: bool) -> list[Statement]:
    versions = {_key(row): row for row in rows["versions"]}
    yanks = {_key(row): row for row in rows["yanks"]}
    deletions = {_key(row): row for row in rows["deletions"]}
    claims = {row["namespace"]: row for row in rows["claims"]}
    invalid = sorted(_subject(k) for k in versions if not valid(*k) and k not in deletions)
    if invalid:
        named = ", ".join(repr(subject) for subject in invalid)
        raise HubError(
            f"the registry log cannot name these invalid versions: {named}. Delete them with "
            "`mendari registry delete` on the previous release before migrating",
            409,
        )
    if (yanks.keys() | deletions.keys()) - versions.keys():
        raise _mismatch()

    evidence = _originals(rows["events"], claims, approving=approving)
    public = []
    for key, version in sorted(versions.items()):
        namespace, _, _ = key
        subject = _subject(key)
        metadata = _object(version["metadata"])
        for table, source in (("versions", versions), ("yanks", yanks), ("deletions", deletions)):
            if key in source:
                original = evidence.pop((table, subject), None)
                if original is None:
                    raise _mismatch()
                _check_version(table, source[key], original, version, metadata)
        claim = claims.get(namespace)
        if not valid(*key) or (
            not approving and claim is not None and claim["status"] != "approved"
        ):
            continue
        if key not in deletions:
            public.append(publication(version, metadata["digest"]))
        if key in yanks:
            public.append(withdrawal(yanks[key], "yank"))
        elif key in deletions:
            public.append(withdrawal(deletions[key], "delete"))
    if evidence:
        raise _mismatch()
    return public


def approval_reads(opening: Opening, namespace: str, backend: str) -> None:
    """Each source row, its own event and its neighbours, read under the same lock
    as a racing recall or deletion. The claim itself is already in the opening."""
    if not NAME.fullmatch(namespace):
        raise HubError("no claim on that namespace", 404)
    for table in ("versions", "yanks", "deletions"):
        opening.read(table, f"SELECT * FROM hub_{table} WHERE namespace = ?", (namespace,))
    # Read by namespace prefix independently of the rows: even removing a version
    # together with its tombstone must not hide a committed withdrawal. A namespace
    # has no wildcard. SQLite's case-sensitive GLOB uses the subject index.
    match, wildcard = ("GLOB", "*") if backend == "sqlite" else ("LIKE", "%")
    opening.read(
        "events",
        "SELECT e.*, (SELECT seq FROM hub_log_leaves WHERE leaf = 0) AS bridge, "
        "(SELECT hash FROM hub_events WHERE seq < e.seq ORDER BY seq DESC LIMIT 1) AS previous, "
        "(SELECT prev_hash FROM hub_events WHERE seq > e.seq ORDER BY seq LIMIT 1) AS following "
        f"FROM hub_events e WHERE e.subject {match} ? OR e.subject = ? ORDER BY e.seq",
        (f"{namespace}/{wildcard}", f"namespace:{namespace}"),
    )


def at_approval(found: Found) -> list[Statement]:
    rows = {table: found.rows("claim" if table == "claims" else table) for table in _TABLES}
    return _statements(rows, approving=True)


def at_opening(db: Session) -> list[Statement]:
    """A single Postgres read of the sources and the old chain, without archive bytes.
    The database clock travels with it so the first statement follows the old head."""
    if db.kind == "postgres":
        sql = " UNION ALL ".join(
            f"SELECT '{table}' AS kind, row_to_json(r) AS data FROM hub_{table} r"
            for table in _TABLES
        )
        read = db.all(
            sql + f" UNION ALL SELECT 'clock', json_build_object('now', {db_now(db.kind)})"
        )
        rows: dict[str, list[dict[str, Any]]] = {table: [] for table in (*_TABLES, "clock")}
        for result in read:
            rows[result["kind"]].append(result["data"])
        rows["events"].sort(key=lambda event: event["seq"])
        if rows["events"]:
            db.head_rows["hub_events"] = {**rows["events"][-1], "db_now": rows["clock"][0]["now"]}
    else:
        rows = {table: db.all(f"SELECT * FROM hub_{table}") for table in _TABLES}
        rows["events"].sort(key=lambda event: event["seq"])
    if rows["events"]:  # The old head's time enters the bridge, even with no statements.
        try:
            log_format.ms(rows["events"][-1]["created_at"])
        except log_format.LogRefused:
            raise _mismatch() from None
    return _statements(rows, approving=False)
