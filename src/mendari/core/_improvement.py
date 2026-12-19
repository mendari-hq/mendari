# SPDX-License-Identifier: Apache-2.0
"""Evidence for an AgentStore improvement dataset (ADR-0041).

Everything here reads the caller's one snapshot, outside the chain lock. Check just the
relevant events, their adjacent links and the rows they commit to. Full chain verification
and external checkpoints remain the auditor's job. The caller turns any bad evidence into
one refusal, without naming a case, its contents, its source or a key.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator, Mapping, Sequence
from io import BytesIO
from typing import Any

from mendari.core import audit, site_cases, tenancy
from mendari.core.db import Session, _dataset_bytes, _record_bytes
from mendari.core.phi import PhiPolicy

# The build route's maximum. Each lookup takes only the requested ids, with a second
# bound in bytes for the records and input seals. A version's history is bounded too.
MAX_CASES = 5000
_BATCH = 256
_MAX_VERSIONS = 128
_EVENT_BYTES = 16 * 1024
_DIGEST = re.compile(r"sha256:[a-f0-9]{64}")


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("unavailable dataset evidence")


def _once(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(items)
    _require(len(items) == len(result))
    return result


def evidence_object(text: str) -> dict[str, Any]:
    """No last-value-wins interpretation of a stored reference, header or report."""
    value = json.loads(text, object_pairs_hook=_once)
    if not isinstance(value, dict):
        raise ValueError("unavailable dataset evidence")
    return value


def _ordinary(record: Mapping[str, Any]) -> None:
    """A name, an id or unrelated provenance says nothing about the source of a case."""
    from mendari.evals.corrections import FORMAT

    _require(record.get("format") != FORMAT)
    attributes = record.get("attributes")
    if isinstance(attributes, dict):
        _require(attributes.get(site_cases.EXPORTED_BY) != site_cases.EXPORT)
    provenance = record.get("provenance")
    if isinstance(provenance, dict):
        for label in provenance.values():
            if isinstance(label, dict):
                _require("decision" not in label and "overrode" not in label)


def check_agent_file(raw: bytes) -> None:
    """Refuse recognizable case records before storing or reopening an agent file.

    A manifest edit can name any covered file. Inspect plausible JSON Lines records
    independently of the path, including escaped keys and duplicate members. Leave
    ordinary syntax and schema problems to the version's existing validation.
    """
    if not any(key in raw for key in (b'"provenance"', b'"exported_by"', b'"format"', b"\\u")):
        return
    decoder = json.JSONDecoder(object_pairs_hook=_once)
    for encoded in BytesIO(raw):
        if not encoded.lstrip().startswith(b"{"):
            continue
        try:
            record = decoder.decode(encoded.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(record.get("input"), dict):
            _ordinary(record)


def case_id(value: object) -> bool:
    """An original decision ID can also have been supplied through the library."""
    return isinstance(value, str) and bool(value.strip()) and tenancy.fits(value)


def cases(raw: bytes, kind: str) -> Iterator[dict[str, Any]]:
    """Read the original lines. Only LF ends a line, as in load_dataset. Duplicate object
    keys can conceal provenance even on an upload. Never substitute a loader's default id."""
    _require(kind in ("upload", "improvement"))
    seen: set[str] = set()
    decoder = json.JSONDecoder(object_pairs_hook=_once)
    for encoded in BytesIO(raw):
        line = encoded.decode("utf-8")
        if not line.strip():
            continue
        record = decoder.decode(line)
        _require(isinstance(record, dict) and isinstance(record.get("input"), dict))
        if kind == "improvement":
            _require(len(seen) < MAX_CASES)
            key = record["id"]
            _require(case_id(key) and key not in seen)
            seen.add(key)
        else:
            _ordinary(record)
        yield record


def check_document(raw: bytes, kind: str) -> None:
    """Check the bytes at admission without holding a second parsed dataset in memory."""
    _require(sum(1 for _ in cases(raw, kind)) > 0)


def _marks(keys: Sequence[str]) -> str:
    return ", ".join("?" for _ in keys)


def _bytes(db: Session, *columns: str) -> str:
    """Lengths in bytes, including an embedded NUL on SQLite. Only internal column names."""

    def size(column: str) -> str:
        if db.kind == "postgres":
            return f"octet_length({column})"
        return f"length(CAST({column} AS BLOB))"

    return " + ".join(f"coalesce({size(column)}, 0)" for column in columns)


def _hash(db: Session, column: str) -> str:
    """A damaged hash cannot expand an otherwise bounded read. SQL NULL still means the
    neighboring row does not exist, while a malformed neighbor must fail verification."""
    return f"CASE WHEN {_bytes(db, column)} = 64 THEN {column} ELSE '' END"


def _events(
    db: Session,
    org: str,
    subjects: Sequence[str],
    kinds: tuple[str, ...],
    *,
    decisions: Mapping[str, Any] | None = None,
    records: Mapping[str, Any] | None = None,
    versions: Mapping[str, Any] | None = None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Exactly one of each kind per subject, no erased or purged decision even if a deleted
    ciphertext came back. Use the audit verifier with the actual preceding hash (seq can have
    gaps), also checking what follows. No reads of unrelated events' bodies."""
    wanted = {(subject, kind) for subject in subjects for kind in kinds}
    looked_up = (*kinds, "input.erased", "input.purged") if decisions else kinds
    events = db.all(
        "SELECT e.seq, e.decision_id, e.event, "
        f"CASE WHEN {_bytes(db, 'e.created_at')} <= 64 THEN e.created_at END AS created_at, "
        f"{_hash(db, 'e.prev_hash')} AS prev_hash, {_hash(db, 'e.hash')} AS hash, "
        f"CASE WHEN {_bytes(db, 'e.payload')} <= ? THEN e.payload END AS payload, "
        f"(SELECT {_hash(db, 'p.hash')} FROM audit_events p WHERE p.seq < e.seq "
        "ORDER BY p.seq DESC LIMIT 1) AS prior, "
        f"(SELECT {_hash(db, 'n.prev_hash')} FROM audit_events n WHERE n.seq > e.seq "
        "ORDER BY n.seq LIMIT 1) AS following FROM audit_events e "
        f"WHERE e.decision_id IN ({_marks(subjects)}) AND e.event IN ({_marks(looked_up)}) "
        "LIMIT ?",
        (_EVENT_BYTES, *subjects, *looked_up, len(wanted) + 1),
    )
    found = {(e["decision_id"], e["event"]): e for e in events}
    _require(len(events) == len(wanted) and found.keys() == wanted)
    owners = dict.fromkeys(subjects, org)
    # What each record's `decision.created` chained: the hash of its text as kept.
    digests = {key: audit._record_sha(row["record"]) for key, row in (decisions or {}).items()}
    for event in events:
        payload = audit._parsed(event["payload"])
        _require(isinstance(payload, dict) and payload.get("org") == org)
        if event["event"] == "review.resolved":
            _require("human_override" in payload)
        if decisions and event["event"] == "decision.created":
            # The writer stores canonical JSON. Also hash the exact text, since parsing an
            # altered record with duplicate keys could recover the original object.
            raw = decisions[event["decision_id"]]["record"]
            _require(
                isinstance(raw, str)
                and hashlib.sha256(raw.encode()).hexdigest() == payload.get("record_sha256")
            )
        prior = event["prior"] if event["prior"] is not None else audit.GENESIS
        _require(
            bool(re.fullmatch("[a-f0-9]{64}", prior))
            and event["following"] in (None, event["hash"])
        )
        broken = audit._chain_break(
            event,
            prior,
            expected={},
            records=records or {},
            digests=digests,
            rows_of=decisions or {},
            stored=versions or {},
            states={},
            owners=owners,
            subjects=owners,
        )
        _require(broken is None)
    return found


def source_gone(db: Session, ids: Sequence[str]) -> bool:
    """Whether any of these decisions had its input erased or purged, as the chain says."""
    for start in range(0, len(ids), _BATCH):
        batch = ids[start : start + _BATCH]
        if db.one(
            f"SELECT 1 AS gone FROM audit_events WHERE decision_id IN ({_marks(batch)}) "
            "AND event IN ('input.erased', 'input.purged') LIMIT 1",
            tuple(batch),
        ):
            return True
    return False


def stored(db: Session, org: str, dataset_id: str) -> dict[str, Any] | None:
    """Bound the check report and dataset independently using the actual byte lengths."""
    from mendari import settings

    metadata = ("id", "org", "name", "state", "kind", "digest", "agent_id", "created_by", "sha256")
    return db.one(
        f"SELECT {', '.join(metadata)}, cases, sealed, "
        f"CASE WHEN {_bytes(db, 'report')} <= ? THEN report END AS report, "
        f"CASE WHEN {_bytes(db, 'data')} <= CASE WHEN kind = 'upload' THEN ? ELSE ? END "
        "THEN data END AS data FROM store_datasets WHERE org = ? AND id = ? "
        f"AND {_bytes(db, *metadata)} <= ?",
        (
            _dataset_bytes(),
            max(settings.store_org_bytes(), settings.DEFAULT_STORE_ORG_BYTES),
            _dataset_bytes(),
            org,
            dataset_id,
            _EVENT_BYTES,
        ),
    )


def committed(db: Session, row: Mapping[str, Any], raw: bytes) -> int:
    """Check the bytes and every field the creation event committed before parsing any case."""
    _require(row["sha256"] == hashlib.sha256(raw).hexdigest())
    _require(type(row["cases"]) is int and row["cases"] > 0)
    check = evidence_object(row["report"])
    _require(
        check["dataset"] == row["name"]
        and check["sha256"] == row["sha256"]
        and type(check["cases"]) is int
        and check["cases"] == row["cases"]
    )
    subject, kind = f"store_dataset:{row['id']}", "store_dataset.created"
    event = _events(db, row["org"], [subject], (kind,))[subject, kind]
    expected = {
        "org": row["org"],
        "dataset": row["id"],
        "sha256": row["sha256"],
        "kind": row["kind"],
        "cases": row["cases"],
        "by": row["created_by"],
    }
    _require(event["payload"] == audit._canonical(expected))
    return int(event["seq"])


def job_commitment(
    db: Session, org: str, job: Mapping[str, Any], recorded: Mapping[str, Any] | None = None
) -> int:
    """Authenticate the original target and dataset hash, and a saved report if present.
    The event does not contain the dataset id or name. A stored source must have existed
    before this job, and a report must follow it."""
    subject, kind = f"store_job:{job['id']}", "store_job.created"
    event = _events(db, org, [subject], (kind,))[subject, kind]
    expected = {
        "org": org,
        "job": job["id"],
        "digest": job["digest"],
        "dataset_sha256": job["dataset_sha256"],
        "by": job["created_by"],
    }
    if "agent" in job:
        expected["agent"] = job["agent"]
    _require(event["payload"] == audit._canonical(expected))
    if recorded is not None:
        subject, kind = f"eval:{job['report_id']}", "eval.recorded"
        saved = _events(db, org, [subject], (kind,))[subject, kind]
        _require(saved["seq"] > event["seq"] and saved["payload"] == audit._canonical(recorded))
    return int(event["seq"])


def agent_ids(db: Session, org: str, digest: str, *, before: int | None = None) -> list[str]:
    """The draft's agent and the agent originally copied, across edits. The builder selects
    by agent id across versions. Each case must still match its own deciding digest."""
    columns = (*audit.STORE_VERSION_COLUMNS, "pulled", "state")
    selected = [f"v.{column}" for column in columns]
    size = _bytes(db, *selected)
    # The recursive part carries only ids and lengths. A cycle, missing parent or a walk
    # past either bound leaves no complete path to a root and fails closed below.
    limit = _dataset_bytes()
    rows = db.all(
        "WITH RECURSIVE path(id, parent, depth, used) AS ("
        f"SELECT v.id, v.parent_digest, 1, {size} FROM store_versions v "
        "WHERE v.org = ? AND v.digest = ? UNION ALL "
        f"SELECT v.id, v.parent_digest, p.depth + 1, p.used + {size} "
        "FROM path p JOIN store_versions v ON v.org = ? AND v.digest = p.parent "
        "WHERE p.depth < ? AND p.used <= ?) "
        f"SELECT {', '.join(selected)} FROM path p JOIN store_versions v ON v.id = p.id "
        "WHERE v.org = ? AND p.used <= ? ORDER BY p.depth",
        (org, digest, org, _MAX_VERSIONS, limit, org, limit),
    )
    _require(bool(rows) and rows[-1]["parent_digest"] is None)
    if before is None:
        _require(rows[0]["state"] in ("draft", "promoted", "retired"))
    versions = {row["id"]: row for row in rows}
    _require(len(versions) == len(rows))
    subjects = [f"store_version:{key}" for key in versions]
    kind = "store_version.created"
    events = _events(db, org, subjects, (kind,), versions=versions)
    agent = rows[0]["agent_id"]
    for row, subject in zip(rows, subjects, strict=True):
        seq = events[subject, kind]["seq"]
        _require((before is None or seq < before) and row["agent_id"] == agent)
        before = seq
        _require((row["parent_digest"] is not None) == (row["source"] == "edit"))
        _require((row["copied_from"] is not None) == (row["source"] == "copy"))
    root = rows[-1]
    if root["source"] == "copy":
        copied = audit._parsed(root["copied_from"])
        _require(isinstance(copied, dict) and isinstance(copied.get("id"), str))
        _require(
            bool(copied["id"].strip())
            and isinstance(copied["version"], str)
            and bool(copied["version"].strip())
            and bool(_DIGEST.fullmatch(copied["digest"]))
        )
        return [agent, copied["id"]]
    _require(root["source"] in ("upload", "hub"))
    return [agent]


# The verifier reads these immutable columns and measures, and the review. Do not fetch
# unrelated workflow fields, observed outcomes, notes or sealed evidence.
_SOURCE_TEXT = tuple(
    f"d.{column}"
    for column in (
        *audit._DECISION_CHAINED,
        "record",
        "agent_digest",
        "review_status",
        "final_label",
        "resolved_at",
        "reviewer",
    )
)
_SOURCE = ", ".join(_SOURCE_TEXT) + (
    ", d.confidence, d.latency_ms, d.cost_usd, d.refused, d.provider_errors, d.human_override, "
    "i.ciphertext, i.created_at AS input_at"
)
_JOIN = "FROM decisions d LEFT JOIN decision_inputs i ON i.decision_id = d.id WHERE d.org = ?"


def selection(db: Session, org: str, digest: str, limit: int) -> tuple[list[str], str]:
    """Commit to the ordered candidates of labelled() without opening a single input.

    Include skipped and outcome-only rows because they can change where labelled()
    cuts off. Input-read events do not change the selection. Source authentication
    and the final head check are still required before publishing the dataset.
    """
    _require(1 <= limit <= MAX_CASES)
    agents = agent_ids(db, org, digest)
    stamp = hashlib.sha256(
        audit._canonical(["review-selection/1", org, digest, limit, agents]).encode()
    )
    columns = ("id", "final_label", "human_override", "reviewer", "resolved_at", "agent_digest")
    sizes = _bytes(db, *("d." + c for c in columns if c != "human_override"))
    selected = ", ".join(f"CASE WHEN {sizes} <= 4096 THEN d.{c} END AS {c}" for c in columns)
    for agent in agents:
        rows = db.all(
            f"SELECT {selected}, CASE WHEN i.decision_id IS NULL THEN 0 ELSE 1 END AS available "
            "FROM decisions d LEFT JOIN decision_inputs i ON i.decision_id = d.id "
            "WHERE d.org = ? AND d.agent_id = ? AND (d.final_label IS NOT NULL "
            "OR d.observed_label IS NOT NULL) ORDER BY d.created_at DESC, d.id LIMIT ?",
            (org, agent, limit),
        )
        stamp.update(audit._canonical([agent, len(rows)]).encode())
        for row in rows:
            _require(isinstance(row["id"], str) and bool(row["id"]))
            stamp.update(audit._canonical([*(row[c] for c in columns), row["available"]]).encode())
    return agents, stamp.hexdigest()


def _parts(db: Session, org: str, ids: list[str]) -> Iterator[list[str]]:
    """Bound large columns before loading them. The sizes and the bodies read from the
    very same snapshot, with the owner's predicate on both statements."""
    size = _bytes(db, *_SOURCE_TEXT, "i.ciphertext", "i.created_at")
    limit = _record_bytes()
    for start in range(0, len(ids), _BATCH):
        batch = ids[start : start + _BATCH]
        sizes = db.all(
            f"SELECT d.id, {size} AS held {_JOIN} AND d.id IN ({_marks(batch)})",
            (org, *batch),
        )
        _require(len(sizes) == len(batch))
        part: list[str] = []
        used = 0
        for row in sizes:
            _require(row["held"] <= limit)
            if used + row["held"] > limit:
                yield part
                part, used = [], 0
            part.append(row["id"])
            used += row["held"]
        yield part


def _input(
    policy: PhiPolicy, row: Mapping[str, Any], record: Mapping[str, Any], *, sealed: bool
) -> Any:
    """An inline input is itself committed. A seal must still open for this decision. A
    matching hash alone never supplies a body, nor does the dataset supply a missing input."""
    value = record["input"]
    if value is None:
        _require(sealed and policy.mode == "encrypt" and isinstance(row["ciphertext"], str))
        _require(row["input_at"] == row["created_at"])
        value = policy.decrypt(row["id"], row["ciphertext"])
    else:
        _require(row["ciphertext"] is None)
    _require(isinstance(value, dict))
    # A legacy unkeyed digest stays unkeyed after encrypt is turned on. Refuse an HMAC
    # from an unavailable epoch. PHI read keys only rotate the seal.
    hashed = record["input_hash"]
    original = PhiPolicy() if isinstance(hashed, str) and hashed.startswith("sha256:") else policy
    _require(original.input_hash(value) == hashed)
    return value


def sources(
    db: Session,
    policy: PhiPolicy,
    org: str,
    digest: str,
    agent_id: str,
    records: list[dict[str, Any]],
    *,
    sealed: bool,
    before: int | None = None,
) -> str:
    """Verify every correction against its committed source and return this snapshot's head.
    The builder and consumers remain responsible for recording their authorized input reads."""
    eligible = agent_ids(db, org, digest, before=before)
    _require(eligible[0] == agent_id)
    return reviewed(db, policy, org, eligible, records, sealed=sealed, before=before)


def reviewed(
    db: Session,
    policy: PhiPolicy,
    org: str,
    eligible: Sequence[str],
    records: list[dict[str, Any]],
    *,
    sealed: bool,
    before: int | None = None,
) -> str:
    """Authenticate the projection at the library boundary as well as for stored versions."""
    from mendari.evals.corrections import correction

    _require(policy.mode != "hash" and 0 < len(records) <= MAX_CASES)
    by_id = {case["id"]: case for case in records}
    _require(len(by_id) == len(records))
    for part in _parts(db, org, list(by_id)):
        rows = db.all(
            f"SELECT {_SOURCE} {_JOIN} AND d.id IN ({_marks(part)})",
            (org, *part),
        )
        decisions = {row["id"]: row for row in rows}
        _require(decisions.keys() == set(part))
        originals = {key: audit._parsed(row["record"]) for key, row in decisions.items()}
        events = _events(
            db,
            org,
            part,
            ("decision.created", "review.resolved"),
            decisions=decisions,
            records=originals,
        )
        for key, row in decisions.items():
            made = events[key, "decision.created"]["seq"]
            reviewed = events[key, "review.resolved"]["seq"]
            _require(made < reviewed and (before is None or reviewed < before))
            record = originals[key]
            _require(row["agent_id"] in eligible and row["outcome"] in audit._REVIEWABLE)
            _require(bool(row["reviewer"].strip()) and bool(row["final_label"]))
            recommendation = row["recommendation"]
            override = None if recommendation is None else int(recommendation != row["final_label"])
            _require(row["human_override"] == override)
            version = record["agent"]["digest"]
            # Pre-0.3.0 decisions lack the redundant row digest. The exact
            # record and its authenticated creation digest were checked above.
            if row["agent_digest"] is None:
                _require(record.get("workflow_run") is None and record.get("shadow") is None)
            _require(bool(_DIGEST.fullmatch(version)) and row["agent_digest"] in (None, version))
            value = _input(policy, row, record, sealed=sealed)
            item = {**row, "record": {**record, "input": value}}
            # Comparing canonical JSON distinguishes false from 0, and 1 from 1.0.
            _require(audit._canonical(correction(item)) == audit._canonical(by_id[key]))
    head = db.one(f"SELECT {_hash(db, 'hash')} AS hash FROM audit_events ORDER BY seq DESC LIMIT 1")
    if not head or not re.fullmatch("[a-f0-9]{64}", head["hash"]):
        raise ValueError("unavailable dataset head")
    return str(head["hash"])
