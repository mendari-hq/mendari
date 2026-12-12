# SPDX-License-Identifier: Apache-2.0
"""Historical answers for the agent store's signed-in writes (ADR-0037).

The event provides the subject and actor. Some public fields, including the
timestamp, promotion reference and note, exist only on the business row. Bind
that projection to this exact use of the key without keeping a second copy.
A replacement promotion also names its adjacent retirement's predecessor.
"""

from __future__ import annotations

import hmac
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from mendari.core import _improvement, idempotency, ids, tenancy, upload_lease
from mendari.core.audit import AuditStore, _parsed, _sha, store_version_sha256
from mendari.core.db import GUARD, Session, Write
from mendari.core.idempotency import Claim, KeyRow, Replay, commit_reserved
from mendari.core.spec import is_version
from mendari.log_format import event_hash

_UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
_RUN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_COUNT = re.compile(r"0|[1-9][0-9]{0,14}")
_HASH = re.compile(r"[0-9a-f]{64}")
_KEY_ID = re.compile(r"ed25519:[0-9a-f]{16}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
CREATED = "store_version.created"
BEGUN = "store_upload.begun"
PART = "store_upload.part"
PROPOSAL = "store_dataset.proposal"
TESTS = "store_version.tests/1"
MAX_TEST_CASES = 500
JOB = "store_job.created"
IMPROVEMENT = "store_dataset.improvement"
DATASET = "store_dataset.created"
_CHOICES = {
    "store_dataset.proposal_accepted": "accepted",
    "store_dataset.proposal_dismissed": "dismissed",
}
_REFERENCES = {
    JOB: {"job": _UUID, "digest": _DIGEST, "dataset_sha256": _HASH},
    PROPOSAL: {"dataset": _UUID, "digest": _DIGEST},
    "store_key.added": {"key_id": _KEY_ID},
    "store_key.revoked": {"key_id": _KEY_ID},
    "store_version.withdrawn": {"digest": _DIGEST},
    "store_version.promoted": {"digest": _DIGEST, "promotion": _UUID},
    "store_version.retired": {"digest": _DIGEST, "promotion": _UUID},
}


def promotion_shown(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "agent_id": row["agent_id"],
        "digest": row["digest"],
        "version": row["version"],
        "authors": json.loads(row["authors"]),
        "approver": row["approver"],
        "reports": json.loads(row["reports"]),
        "reference": row["reference"],
        "note": row["note"],
        "automate": bool(int(row["automate"])),
        "created_at": row["created_at"],
        "retired_at": row["retired_at"],
        "retired_by": row["retired_by"],
    }


def _binding(key: Claim | KeyRow, last: str, prior: str | None, answer: Mapping[str, Any]) -> str:
    owner = key.owner if isinstance(key, Claim) else key.claim
    return _sha(["store-admin/1", key.key_hash, key.fingerprint, owner, last, prior, answer])


def commit_upload(
    store: AuditStore,
    db: Session,
    claim: Claim | None,
    writes: list[Write],
    answer: dict[str, Any],
) -> None:
    """Upload state is temporary. Keep the exact receipt under the request's own guard."""
    if claim is None:
        db.commit_with(writes, "")
        return
    values = (
        (str(answer["size"]), answer["sha256"], answer["created_at"])
        if claim.result_kind == BEGUN
        else (str(answer["part"]), str(answer["received"]))
    )
    refs = (answer["upload"], *values, _binding(claim, claim.result_kind, None, answer))
    guarded = [replace(change, when=GUARD) for change in writes]
    db.commit_with([*store.key_written(db, claim, refs), *guarded], "")
    store.key_settled(db, claim, refs)


def _upload(key: KeyRow) -> Replay | None:
    """Replay metadata even after cleanup. No upload row or part is recreated."""
    begun = key.result_kind == BEGUN
    if len(key.ids) != (5 if begun else 4) or not _UUID.fullmatch(key.ids[0]):
        return None
    upload, first, second, *extra, digest = key.ids
    if not re.fullmatch(r"0|[1-9][0-9]{0,18}", first):
        return None
    if begun:
        if first == "0" or not _HASH.fullmatch(second):
            return None
        try:
            stamp = datetime.fromisoformat(extra[0])
        except ValueError:
            return None
        if stamp.tzinfo != UTC:
            return None
        answer = {"upload": upload, "size": int(first), "sha256": second, "created_at": extra[0]}
    else:
        if not re.fullmatch(r"[1-9][0-9]{0,18}", second):
            return None
        answer = {"upload": upload, "part": int(first), "received": int(second)}
    if _binding(key, key.result_kind, None, answer) != digest:
        return None
    return Replay(answer)


def _work_hash(kind: str, hashed: str, fingerprint: str, work: tuple[str, ...]) -> str:
    domain = "store-admission/1" if kind == CREATED else f"store-work/1/{kind}"
    return _sha([domain, hashed, fingerprint, *work])


def work_ids(kind: str, hashed: str, fingerprint: str, target: str | None) -> tuple[str, ...]:
    """Reserve one identifier with any resolved inputs outside the request."""
    ident = str(ids.uuid4())
    work = (ident,) if target is None else (ident, target)
    return (*work, _work_hash(kind, hashed, fingerprint, work))


def test_selection(claim: Claim, commitment: str) -> tuple[str, ...]:
    """Append the resolved work to this test run without drawing a second id."""
    work = (claim.ids[0], commitment)
    return (*work, _work_hash(TESTS, claim.key_hash, claim.fingerprint, work))


def pull_registry(address: str) -> str:
    """The configured endpoint, including its path, before the first registry request."""
    return _sha(["store-pull-registry/1", address.rstrip("/")])


def pull_selection(
    claim: Claim, agent_id: str, metadata: Mapping[str, Any]
) -> tuple[str, ...] | None:
    """Keep the bounded version for the next exact lookup, and a commitment to
    the artifact, signer and time used to check revocation. Never keep a listing."""
    version = metadata.get("version")
    if (
        not is_version(version)
        or any(
            not isinstance(metadata.get(name), str) or not check.fullmatch(metadata[name])
            for name, check in (("key_id", _KEY_ID), ("digest", _DIGEST), ("archive_sha256", _HASH))
        )
        or any(
            metadata.get(name) is not None and not isinstance(metadata[name], str)
            for name in ("published_at", "publisher_type")
        )
    ):
        return None
    selected = _sha(
        [
            "store-pull/1",
            agent_id,
            version,
            metadata["key_id"],
            metadata["digest"],
            metadata["archive_sha256"],
            metadata.get("published_at"),
        ]
    )
    work = (*claim.ids[:2], version, selected)
    return (*work, _work_hash(CREATED, claim.key_hash, claim.fingerprint, work))


def reserved_work(row: KeyRow, *, kind: str, targeted: bool, source: str | None) -> bool:
    """A takeover can never substitute a new id, source or request."""
    return (
        row.state in ("reserved", "released")
        and row.status is None
        and row.result_kind == kind
        and row.parts == 1
        and (
            len(row.ids) == (3 if targeted else 2)
            or (kind == TESTS and len(row.ids) == 3 and _HASH.fullmatch(row.ids[1]) is not None)
            or (
                source == "hub"
                and len(row.ids) == 5
                and is_version(row.ids[2])
                and _HASH.fullmatch(row.ids[3]) is not None
            )
        )
        and _UUID.fullmatch(row.ids[0]) is not None
        and (kind != TESTS or (not row.part_rows and _RUN.fullmatch(row.ids[0]) is not None))
        and (not targeted or _HASH.fullmatch(row.ids[1]) is not None)
        and row.ids[-1] == _work_hash(kind, row.key_hash, row.fingerprint, row.ids[:-1])
    )


def _test_proof(store: AuditStore, key: KeyRow, fields: tuple[str, ...]) -> str:
    return idempotency._keyed(
        idempotency.derived_key(store.phi.hash_key),
        "store-test-receipt/1",
        key.org,
        key.principal,
        key.key_hash,
        key.route,
        key.fingerprint,
        key.result_kind,
        key.claim,
        str(key.generation),
        str(key.created_at),
        str(key.expires_at),
        *fields,
    )


@dataclass(frozen=True)
class TestReceipt:
    """The only new facts that the author can recover from a completed run."""

    digest: str
    passed: int
    failed: int
    proposed: tuple[int, int] | None

    def references(self, store: AuditStore, key: KeyRow) -> tuple[str, ...]:
        # The run id and work commitment survive takeover. Two dashes
        # distinguish no input access from an authorized empty selection.
        counts = (self.passed, self.failed, *(self.proposed or ()))
        if (
            not _DIGEST.fullmatch(self.digest)
            or any(type(n) is not int or not _COUNT.fullmatch(str(n)) for n in counts)
            or self.passed + self.failed > MAX_TEST_CASES
        ):
            raise ValueError("invalid test totals")
        fields = (
            key.ids[0],
            key.ids[1],
            self.digest,
            str(self.passed),
            str(self.failed),
            "-" if self.proposed is None else str(self.proposed[0]),
            "-" if self.proposed is None else str(self.proposed[1]),
        )
        return (*fields, _test_proof(store, key, fields))


def replay_tests(store: AuditStore, key: KeyRow, *, reader: bool) -> Replay | None:
    """Verify the entire receipt before projecting the counts this caller can still see."""
    if (
        tenancy.current() != key.org
        or key.result_kind != TESTS
        or key.part_rows
        or len(key.ids) != 8
        or not _RUN.fullmatch(key.ids[0])
    ):
        return None
    _, work, digest, passed, failed, accepted, missed, proof = key.ids
    if (
        not _HASH.fullmatch(work)
        or not _DIGEST.fullmatch(digest)
        or not _COUNT.fullmatch(passed)
        or not _COUNT.fullmatch(failed)
        or int(passed) + int(failed) > MAX_TEST_CASES
        or (
            (accepted, missed) != ("-", "-")
            and (not _COUNT.fullmatch(accepted) or not _COUNT.fullmatch(missed))
        )
        or not _HASH.fullmatch(proof)
        or not hmac.compare_digest(proof, _test_proof(store, key, key.ids[:-1]))
    ):
        return None
    replay = Replay(
        {"digest": digest, "passed": int(passed), "failed": int(failed), "proposed": None},
        {"cases": "not_kept"},
    )
    if reader and accepted != "-":
        replay.body["proposed"] = {"passed": int(accepted), "failed": int(missed)}
        replay.unavailable["proposed.cases"] = "not_kept"
    return replay


def job_target(
    named: Mapping[str, Any],
    ref: Mapping[str, str],
    variants: Mapping[str, str] | None,
    stored: tuple[str, int, bool] | None,
) -> str:
    """Bind the selected build, dataset locator, stored content and requested variants."""
    return _sha(["store-job-target/1", named, ref, dict(variants or {}), stored])


def queued_job(row: Mapping[str, Any]) -> dict[str, Any]:
    """Creation is always queued, even if another worker already finished this job."""
    return {
        "id": row["id"],
        **json.loads(row["target"]),
        "dataset": json.loads(row["dataset"]),
        "dataset_sha256": row["dataset_sha256"],
        "config": json.loads(row["config"]),
        "state": "queued",
        "done": 0,
        "total": int(row["total"]),
        "report_id": None,
        "error": None,
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "finished_at": None,
    }


def _job_proof(
    key: Claim | KeyRow, event: Mapping[str, Any], answer: dict[str, Any], cases: int, mode: str
) -> str:
    return _binding(
        key, event["hash"], event["prev_hash"], {"queued": answer, "cases": cases, "mode": mode}
    )


def commit_job(
    db: Session,
    claim: Claim | None,
    event: Mapping[str, Any],
    changes: Sequence[Write],
    answer: dict[str, Any],
    cases: int,
    *,
    improvement: bool,
) -> None:
    if claim is None:
        db.commit_with(changes, "")
        return
    mode = "reviewed" if improvement else "ordinary"
    proof = _job_proof(claim, event, answer, cases, mode)
    result = (answer["id"], event["prev_hash"], event["hash"], mode, proof)
    commit_reserved(claim, db, changes, result_ids=result)


def _job(store: AuditStore, key: KeyRow) -> Replay | None:
    if len(key.ids) != 5 or not _UUID.fullmatch(key.ids[0]):
        return None
    ident, before, expected, mode, proof = key.ids
    if mode not in ("ordinary", "reviewed") or not all(
        _HASH.fullmatch(v) for v in (before, expected, proof)
    ):
        return None
    subject = "store_job:" + ident
    with store._db.snapshot() as db:
        row = db.one(
            "SELECT j.id,j.target,j.dataset,j.dataset_sha256,j.dataset_cases,j.config,j.total,"
            "j.created_by,j.created_at,e.decision_id,e.event,e.payload,e.created_at AS event_time,"
            "e.prev_hash,e.hash FROM store_jobs j JOIN audit_events e ON e.prev_hash=? "
            "AND e.decision_id=? WHERE j.org=? AND j.id=?",
            (before, subject, key.org, ident),
        )
    if not row or row["created_by"] != key.principal:
        return None
    event = {**row, "created_at": row["event_time"]}
    payload = _event(event, key, JOB, before, expected)
    if (
        payload is None
        or payload["job"] != ident
        or payload["dataset_sha256"] != row["dataset_sha256"]
    ):
        return None
    try:
        answer = queued_job(row)
        if answer.get("digest") != payload["digest"] or answer.get("agent") != payload.get("agent"):
            return None
        if proof != _job_proof(key, event, answer, int(row["dataset_cases"]), mode):
            return None
    except (ValueError, TypeError, RecursionError):
        return None
    return Replay(answer)


def commit_dataset(
    db: Session,
    claim: Claim | None,
    event: Mapping[str, Any],
    changes: Sequence[Write],
    answer: dict[str, Any],
    *,
    skipped: int | None,
    lease: upload_lease.Lease | None,
    check: Callable[[Sequence[Write]], None],
) -> None:
    """The sealed data, usage, creation event and caller receipt have one outcome."""
    if claim is None:
        upload_lease.commit(db, claim, changes, (), lease, check)
        return
    before, expected = event["prev_hash"], event["hash"]
    proof = _binding(claim, expected, before, {"metadata": answer, "skipped": skipped})
    refs = (answer["id"], before, expected, str(skipped) if skipped is not None else "-", proof)
    upload_lease.commit(db, claim, changes, refs, lease, check)


def dataset_receipt(
    store: AuditStore,
    key: KeyRow,
    metadata: Callable[[str, str], dict[str, Any]],
) -> Replay | None:
    """Recover creation without opening any dataset or reading a single case."""
    if tenancy.current() != key.org or len(key.ids) != 5 or not _UUID.fullmatch(key.ids[0]):
        return None
    ident, before, expected, number, proof = key.ids
    reviewed = key.result_kind == IMPROVEMENT
    if not all(_HASH.fullmatch(v) for v in (before, expected, proof)):
        return None
    if reviewed:
        if not re.fullmatch(r"0|[1-9][0-9]{0,4}", number):
            return None
        skipped = int(number)
    elif number == "-" and key.result_kind == DATASET:
        skipped = None
    else:
        return None
    event = store.replay_event(
        (f"store_dataset:{ident}", before, expected), DATASET, key.org, administrative=True
    )
    if not event:
        return None
    try:
        answer = metadata(key.org, ident)
        if (
            answer["kind"] != ("improvement" if reviewed else "upload")
            or answer["created_by"] != key.principal
            or event["payload"]
            != {
                "org": key.org,
                "by": key.principal,
                "dataset": ident,
                "sha256": answer["sha256"],
                "cases": answer["cases"],
                "kind": answer["kind"],
            }
            or proof != _binding(key, expected, before, {"metadata": answer, "skipped": skipped})
        ):
            return None
    except (ValueError, TypeError, RecursionError):
        return None
    if skipped is not None:
        answer["skipped"] = skipped
    return Replay(answer)


def commit_version(
    db: Session,
    claim: Claim | None,
    event: Mapping[str, Any],
    changes: Sequence[Write],
    *,
    lease: upload_lease.Lease | None = None,
) -> None:
    """The id is reserved before work. The event's exact link is known only here."""
    if claim is None:
        upload_lease.commit(db, claim, changes, (), lease)
        return
    ident = claim.ids[0]
    before, expected = event["prev_hash"], event["hash"]
    proof = _binding(claim, expected, before, {"version": ident})
    upload_lease.commit(db, claim, changes, (ident, before, expected, proof), lease)


def created_version(store: AuditStore, key: KeyRow, source: str) -> dict[str, Any] | None:
    """Check the original version and its creation event in one indexed read.

    The event commits to all immutable columns, including validation, checks,
    copy provenance and any registry origin. No version file is needed.
    """
    if (
        tenancy.current() != key.org
        or key.result_kind != CREATED
        or len(key.ids) != 4
        or not _UUID.fullmatch(key.ids[0])
        or not all(_HASH.fullmatch(part) for part in key.ids[1:])
    ):
        return None
    ident, before, expected, proof = key.ids
    if proof != _binding(key, expected, before, {"version": ident}):
        return None
    subject = f"store_version:{ident}"
    with store._db.session(exclusive=False) as db:
        row = db.one(
            "SELECT v.*, e.payload, e.created_at AS chained_at FROM store_versions v "
            "JOIN audit_events e ON e.prev_hash = ? AND e.hash = ? "
            "AND e.decision_id = ? AND e.event = ? "
            "WHERE v.id = ? AND v.org = ? AND v.created_by = ? AND v.source = ?",
            (before, expected, subject, CREATED, ident, key.org, key.principal, source),
        )
    if row is None:
        return None
    payload = _parsed(row["payload"])
    if (
        not isinstance(payload, dict)
        or event_hash(before, subject, CREATED, row["payload"], row["chained_at"]) != expected
        or payload.get("org") != key.org
        or payload.get("by") != key.principal
        or payload.get("source") != source
        or payload.get("digest") != row["digest"]
        or payload.get("version_sha256") != store_version_sha256(row)
    ):
        return None
    return row


def commit(
    store: AuditStore,
    db: Session,
    claim: Claim | None,
    event: Mapping[str, Any],
    changes: Sequence[Write],
    answer: Mapping[str, Any],
    *,
    retirement: Mapping[str, Any] | None = None,
) -> None:
    """Guard every staged event and business row with the one key insert."""
    digests: tuple[str, ...] = ()
    if claim is not None:
        prior = retirement["prev_hash"] if retirement else None
        binding = _binding(claim, event["hash"], prior, answer)
        digests = (binding,) if prior is None else (binding, prior)
    store.commit_event(db, claim, event, changes, digests=digests)


def _event(
    row: Mapping[str, Any], key: KeyRow, kind: str, before: str, expected: str
) -> dict[str, Any] | None:
    """Verify one link, including its indexed predecessor, actor and result identifiers."""
    subject = row["decision_id"]
    payload = _parsed(row["payload"])
    actor = "approver" if kind == "store_version.promoted" else "by"
    if (
        (row["event"] not in _CHOICES if kind == PROPOSAL else row["event"] != kind)
        or row["prev_hash"] != before
        or row["hash"] != expected
        or not isinstance(payload, dict)
        or payload.get("org") != key.org
        or payload.get(actor) != key.principal
        or (kind == PROPOSAL and not _improvement.case_id(payload.get("case")))
        or any(
            not isinstance(payload.get(name), str) or not pattern.fullmatch(payload[name])
            for name, pattern in _REFERENCES[kind].items()
        )
        or event_hash(before, subject, row["event"], row["payload"], row["created_at"]) != expected
    ):
        return None
    return payload


def _promotion(
    db: Session, key: KeyRow, version_id: str, payload: Mapping[str, Any]
) -> dict[str, Any] | None:
    # The promotion and the version it names must both belong to this organization.
    row = db.one(
        "SELECT p.* FROM store_promotions p JOIN store_versions v "
        "ON v.id = p.version_id AND v.org = p.org AND v.digest = p.digest "
        "AND v.agent_id = p.agent_id AND v.version = p.version "
        "WHERE p.id = ? AND p.org = ? AND p.version_id = ? AND p.digest = ?",
        (payload["promotion"], key.org, version_id, payload["digest"]),
    )
    if not row:
        return None
    if key.result_kind == "store_version.promoted":
        # A later retirement never changes the creation answer.
        row.update(retired_at=None, retired_by=None)
    return promotion_shown(row)


def replay(store: AuditStore, key: KeyRow) -> Replay | None:
    """Rebuild only an intact, scoped result. Never load an agent or read a file."""
    kind = key.result_kind
    if kind in (BEGUN, PART) and tenancy.current() == key.org:
        return _upload(key)
    if kind == JOB and tenancy.current() == key.org:
        return _job(store, key)
    if (
        tenancy.current() != key.org
        or kind not in _REFERENCES
        or len(key.ids) not in ((4, 5) if kind == "store_version.promoted" else (4,))
        or not all(_HASH.fullmatch(part) for part in key.ids[1:])
    ):
        return None
    subject, before, expected, binding, *group = key.ids
    prior = group[0] if group else None
    prefix, _, ident = subject.partition(":")
    if prefix != kind.partition(".")[0] or not _UUID.fullmatch(ident):
        return None
    with store._db.snapshot() as db:
        # One or two unique predecessor lookups. Read the replacement and
        # the version it retired together, in their actual chain order.
        events = db.all(
            "SELECT decision_id, event, payload, created_at, prev_hash, hash FROM audit_events "
            "WHERE prev_hash IN (?, ?) ORDER BY seq",
            (before, prior),
        )
        if len(events) != 1 + len(group) or events[-1]["decision_id"] != subject:
            return None
        payload = _event(events[-1], key, kind, before, expected)
        if payload is None:
            return None
        if prior is not None:
            previous = _event(events[0], key, "store_version.retired", prior, before)
            if previous is None or previous.get("replaced_by") != payload["promotion"]:
                return None
        if kind == PROPOSAL:
            if payload["dataset"] != ident:
                return None
            answer = {field: payload[field] for field in ("dataset", "case", "digest")}
            answer["state"] = _CHOICES[events[-1]["event"]]
        elif prefix == "store_key":
            row = db.one(
                "SELECT key_id, added_by, added_at, revoked_at FROM store_keys "
                "WHERE id = ? AND org = ? AND key_id = ?",
                (ident, key.org, payload["key_id"]),
            )
            if not row:
                return None
            if kind == "store_key.added":
                answer = {**row, "revoked_at": None}
            else:
                answer = {"key_id": row["key_id"], "revoked_at": row["revoked_at"]}
        elif kind == "store_version.withdrawn":
            row = db.one(
                "SELECT org, digest, state, state_at FROM store_versions "
                "WHERE id = ? AND org = ? AND digest = ? AND state = 'withdrawn'",
                (ident, key.org, payload["digest"]),
            )
            if not row:
                return None
            answer = row
        else:
            try:
                promotion = _promotion(db, key, ident, payload)
            except (ValueError, RecursionError, TypeError):
                return None
            if promotion is None:
                return None
            answer = promotion
    if _binding(key, expected, prior, answer) != binding:
        return None
    return Replay(answer)
