# SPDX-License-Identifier: Apache-2.0
"""An organization's agent store (LP-20e, ADR-0016): versions of agents kept in the engine's own
database, keyed by content digest.

- **A version never changes.** Its row's files, id, version and digest are written once
  (`audit.STORE_VERSION_COLUMNS`, hashed into its `store_version.created` event), and only its
  `state` moves, each move one chained event naming its organization: `draft`, `withdrawn`;
  LP-20h adds `promoted` and `retired`. An edit is a new version whose parent is the one it was
  made from. `AuditStore.verify` fails on a row changed past the store, a state no event moved it
  to, or a version with no event.
- **The engine follows the bytes** (ADR-0009). `put` writes the files to a scratch directory,
  loads them as origin `store` (on the bounded engine: RE2, the caps, the CPU budget) and keys
  the version by the digest `load_agent` hashed, never one it is told. Files the digest leaves out
  (`evals/`, a `DECISION_CARD.md`, hidden entries) are not kept, so an uploaded card or
  benchmark is never stored; the card is rendered here (`card`). Each version records what the
  one validation function (`evals/validation.py`) found.
- **Each file is kept once** (`store_files`, by SHA-256), whichever versions and organizations
  hold it; `purge` removes a file no version holds but one withdrawn more than
  `PURGE_AFTER_DAYS` ago. An organization keeps at most `settings.store_org_bytes()` of files
  and datasets, and adds at most its `store_uploads` quota of versions and its `store_datasets`
  quota of datasets a day (`MENDARI_ORG_DAILY_LIMITS`), each quota checked before the costly
  load and checks, and again in the write's own transaction.
- **`load` rebuilds from the database alone**: a serverless instance has no persistent disk,
  only a scratch one, so a version is written there on its first use in a process, checked
  against its digest, and kept in a cache bounded in count and bytes.

- **A version pulled from a registry is kept here too** (`admit_pulled`, source `hub`): what
  `hub/client.py` `fetch` verified as `mendari pull` verifies it, with the record of where it
  came from (`pulled`: the registry, the namespace, the signing key, the archive's SHA-256, what
  was checked), hashed into its `store_version.created` event. It keeps its publisher's id, loads
  as an agent from a registry (origin `hub`, on the same bounded engine), and passes every other
  check, limit and quota a version passes. It arrives a draft like any other: served only once
  someone who did not add it promotes it, and then held to what any agent from a registry is
  (its organization's approval of its digest, its registry's recalls). The keys it was verified
  with are pinned per organization in the database (`OrgPins`), not in a file.

Nothing here is reached by a route: LP-20f mounts them, behind `MENDARI_AGENT_STORE=on` and
memberships mode, once `prerequisites` finds nothing missing."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
import threading
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Final

from mendari.core import (
    _improvement,
    accounts,
    clock,
    idempotency,
    store_admin,
    tenancy,
    upload_lease,
)
from mendari.core.agent import (
    MANIFEST,
    Agent,
    agent_digest,
    digest_covers,
    framing_1,
    load_agent,
    without_folder,
)
from mendari.core.audit import _canonical, _now, store_version_sha256
from mendari.core.db import (
    GUARD,
    Delete,
    Insert,
    Read,
    Session,
    Update,
    Write,
    _dataset_bytes,
    repeatable,
)
from mendari.core.idempotency import KeyRow, Replay
from mendari.core.origin import Origin
from mendari.errors import (
    AgentValidationError,
    DatasetError,
    HubError,
    MendariError,
    NotComparable,
    ProviderError,
    StoreBusy,
    Unavailable,
)

if TYPE_CHECKING:
    from mendari.core.audit import AuditStore
    from mendari.hub.client import Fetched

DRAFT, PROMOTED, RETIRED, WITHDRAWN = "draft", "promoted", "retired", "withdrawn"
STATES = (DRAFT, PROMOTED, RETIRED, WITHDRAWN)
# Where a version came from: an author's signed archive, a copy of an agent served here, an
# edit of another version, or a registry (`HUB`: verified as `mendari pull` verifies one).
HUB: Final = "hub"
SOURCES = ("upload", "copy", "edit", HUB)
RECALL_SEVERITIES = ("low", "medium", "high", "critical")
# A version's files: as many and as large as an archive may hold (`hub/archive.py`).
MAX_FILES = 2000
MAX_FILE_BYTES = 50 * 1024 * 1024
PURGE_AFTER_DAYS = 30  # a withdrawn version's files are freed after this (owner decision 14)
PURGE_BATCH = 1000  # the files one session of `purge` removes, at most (ADR-0038, batch 5)
# The versions `load` keeps built in one process, and the bytes their files take on its disk.
CACHE_VERSIONS = 32
CACHE_BYTES = 256 * 1024 * 1024
MAX_REASON_CHARS = 500
MAX_KEYS = 20  # an organization's authors' keys that are not revoked
MAX_PENDING_UPLOADS = 3  # an organization's archives under way in parts at once
STALE_BATCH = 100  # at most this many abandoned or consumed uploads in one transaction
# An evaluation job still running this many days after it was made is failed by retention's
# idle job sweep, its ledger lines emptied (docs/engineering-standard.md, statement 11).
IDLE_JOB_DAYS = 30
IDLE_JOB_ERROR = f"the job was not finished within {IDLE_JOB_DAYS} days of being made"
# The state of an improvement dataset whose body went with a source's input (`erase_datasets`).
ERASED = "erased"
MAX_PARTS = 64
# Namespaces no agent in a store may take, whatever an organization is called.
STORE_RESERVED = ("mendari", "openhealth")


class StoreError(MendariError):
    """A store request refused: `status` is the HTTP status a route answers with (404 no such
    version of this organization, 409 a conflict with what is stored, 413 over a limit, 429
    over a quota, 503 a check that cannot run now, 422 otherwise). `said` is the sentence an
    answer gives for it, written where it is raised and never taken from an exception nobody
    planned (`tests/test_answer_words.py`)."""

    def __init__(self, message: str, status: int = 422):
        self.status = status
        self.said = message
        super().__init__(message)


class StorageFull(StoreError):
    """Current organization storage usage refuses an otherwise retryable upload."""


class DatasetMoved(StoreError):
    """The chain changed between source validation and the guarded write."""


def answer_words(error: MendariError, unsaid: str | None = None) -> str:
    """What an answer says of an error met on an author's behalf: the words of a refusal written
    for whoever asked (a store's, what is wrong in an agent's files or in a dataset's, why two
    runs are not compared). Of anything else only its type and a provider's fixed code, after
    `unsaid` where it is given: its words were written for another reader, and may quote what a
    library or a service said."""
    if isinstance(error, StoreError | DatasetError | NotComparable):
        return error.said
    if isinstance(error, AgentValidationError):
        return str(AgentValidationError(error.agent, error.problems))
    code = f": {error.code}" if isinstance(error, ProviderError) else ""
    named = f"{type(error).__name__}{code}"
    return named if unsaid is None else f"{unsaid} ({named})"


@dataclass(frozen=True)
class CheckedDataset:
    """One ready dataset in a single snapshot. Keep bodies out of repr and out of responses.
    Only an improvement depends on a live source and carries a head for a committing writer."""

    raw: bytes = field(repr=False)
    name: str
    kind: str
    records: list[dict[str, Any]] = field(repr=False)
    head: str | None
    org: str = field(repr=False)
    dataset_id: str = field(repr=False)
    created_seq: int = field(repr=False)


_DATASET_UNAVAILABLE = "the dataset or its source evidence is unavailable"
_DATASET_METADATA = (
    "id, name, state, created_at, kind, agent_id, digest, sha256, cases, sealed, report, created_by"
)


def _dataset_org(org: str) -> str:
    org = _org(org)
    if tenancy.current() not in (None, org):
        raise StoreError("no such dataset in this organization's store", 404)
    return org


@contextmanager
def _dataset_evidence() -> Iterator[None]:
    """No source details in a refusal. Preserve transient database errors and known statuses."""
    try:
        yield
    except (Unavailable, StoreError):
        raise
    except (MendariError, ValueError, LookupError, TypeError, RecursionError, OverflowError):
        raise StoreError(_DATASET_UNAVAILABLE, 409) from None


@dataclass
class PullReservation:
    """A signed-in author's live claim on one registry version.

    The registry is fixed before network access. Its first complete listing fixes
    the version before even the registry's own first-use pin. A verified log
    update can survive a failed admission. Only the live owner can write one.
    """

    claim: idempotency.Claim
    membership: str
    agent_id: str
    registry: str
    log: tuple[str, str | None] | None = field(default=None, init=False)

    @property
    def version(self) -> str | None:
        return self.claim.ids[2] if len(self.claim.ids) == 5 else None

    def bind(self, metadata: Mapping[str, Any]) -> None:
        if any(
            metadata.get(field) is not None and not isinstance(metadata[field], Mapping)
            for field in ("deleted", "yank")
        ):
            raise StoreError("not added: the registry's withdrawal status is invalid")
        work = store_admin.pull_selection(self.claim, self.agent_id, metadata)
        if self.version is not None:
            if work != self.claim.ids:
                raise StoreError(
                    "The selected registry build changed. Check the listing and use a new key.",
                    409,
                )
            return
        if work is None:
            raise StoreError("not added: the registry's build identifiers are invalid")
        with (
            repeatable(),
            self.claim.keys._db.session(exclusive=False, counter=True, reads=[]) as db,
        ):
            self._stage(db, self.claim.bound_guard(work, finished=False), [])
        self.claim.ids = work

    def author(self) -> Read:
        scope = self.claim.scope
        return Read(
            "SELECT roles FROM memberships WHERE id = ? AND org = ? AND user_id = ? "
            "AND removed_at IS NULL",
            (self.membership, scope.org, scope.principal),
        )

    def check_author(self, rows: Sequence[Mapping[str, Any]]) -> str:
        if not rows or "agent_author" not in json.loads(rows[0]["roles"]):
            raise StoreError("The original membership with the agent author role is required.", 403)
        if self.log is not None and "log_hash" in rows[0] and rows[0]["log_hash"] != self.log[1]:
            # A withdrawal, fork or other new head while the loader was running.
            # Resume verification of this same subject outside the lock.
            raise StoreBusy("row", "the registry log changed during admission")
        return str(rows[0]["roles"])

    def admission(self) -> Read:
        """Read only the companion hash of the log last verified by this fetch.
        Even on a registry without a log, a concurrent first log must be noticed."""
        if self.log is None:
            raise StoreError("not added: the registry check was not completed")
        member = self.author()
        return Read(
            "SELECT roles, (SELECT value FROM settings WHERE name = ?) AS log_hash "
            f"FROM ({member.sql}) AS author",
            (self.log[0], *member.params),
        )

    def pin(self, db: Session, writes: Sequence[Write]) -> None:
        """The pin comparison used the organization's lock. Check the same
        membership again in the write, without holding it across a round trip."""
        roles = self.check_author(db.found[-1])
        guard = self.claim.bound_guard(self.claim.ids, finished=False)
        member = self.author()
        guard = replace(
            guard,
            where=f"{guard.where} AND EXISTS ({member.sql} AND roles = ?)",
            where_params=(*guard.where_params, *member.params, roles),
        )
        self._stage(db, guard, writes)

    def _stage(self, db: Session, guard: Update, writes: Sequence[Write]) -> None:
        db.commit_with([guard, *(replace(write, when=GUARD) for write in writes)], "")
        if db.counts is None:
            # COMMIT alone cannot prove the guard won. A new attempt can inspect
            # the selection and all durable pins after the lease.
            self.claim.unconfirmed = True
            raise StoreBusy("row")
        if db.fenced:
            self.claim.fenced = True
            raise idempotency.ClaimFenced("this pull's reservation changed")


@dataclass(frozen=True)
class Stored:
    """A version as `put` wrote it: `row` is the version as a read of it answers (`version`),
    from what its transaction wrote, so that it is answered with no read after its commit
    (ADR-0029: a busy store there would make a version kept look refused)."""

    id: str
    org: str
    digest: str
    agent_id: str
    version: str
    state: str
    valid: bool
    row: dict[str, Any] = field(default_factory=dict, compare=False)


def _check_path(path: str) -> None:
    """Plain relative segments: no absolute path, `..`, empty segment or backslash."""
    parts = path.split("/")
    if (
        not path
        or "\\" in path
        or "\0" in path
        or PurePosixPath(path).is_absolute()
        or any(part in ("", ".", "..") for part in parts)
    ):
        shown = path if path.isprintable() else ascii(path)
        raise StoreError(f"{shown}: not a path inside an agent")


def _write(files: Mapping[str, bytes], root: Path) -> None:
    """Write an agent's files under `root`. A path that cannot be a file there (a file that is
    also another's directory, a name longer than the filesystem takes) is a `StoreError` naming
    it, as `archive.extract` refuses one, never an `OSError` a route answers with a 500."""
    root.mkdir(parents=True, exist_ok=True)
    base = root.resolve()
    for path, data in files.items():
        target = (base / path).resolve()
        if target == base or not target.is_relative_to(base):
            raise StoreError(f"{path}: not a path inside an agent")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        except OSError as error:
            shown = path if path.isprintable() else ascii(path)
            raise StoreError(f"{shown}: cannot be written ({type(error).__name__})") from None


def _load(root: Path, origin: Origin = "store") -> Agent:
    """The agent at `root` as a store's (or, for a version pulled from a registry, as one from a
    registry: `origin` `hub`), on the bounded engine; a `StoreError` naming why not, without
    `root`, a scratch folder of this process's (`without_folder`). Only the loader's own refusal
    (`AgentValidationError`: what is wrong in these files) is quoted: anything else is named by
    its type, since its words were not written for whoever sent the files."""
    try:
        return load_agent(root, origin=origin)
    except Unavailable:
        raise
    except AgentValidationError as error:
        raise StoreError(f"the agent does not load: {without_folder(error, root)}") from None
    except Exception as error:  # someone else's files: named, never a 500
        raise StoreError(f"the agent does not load ({type(error).__name__})") from None


def _actor(by: str) -> str:
    by = by.strip()
    if not by or len(by) > 200 or not by.isprintable():
        raise StoreError("who acts is named: one line of 1 to 200 characters")
    return by


def _org(org: str) -> str:
    try:
        return accounts.check_org_id(org)
    except ValueError as error:
        raise StoreError(str(error)) from None


def _row(found: Mapping[str, Any]) -> dict[str, Any]:
    """A version's row as the store answers it: its files and validation parsed."""
    return {
        "id": found["id"],
        "org": found["org"],
        "digest": found["digest"],
        "agent_id": found["agent_id"],
        "version": found["version"],
        "files": json.loads(found["files"]),
        "parent_digest": found["parent_digest"],
        "source": found["source"],
        "copied_from": None if found["copied_from"] is None else json.loads(found["copied_from"]),
        "validation": json.loads(found["validation"]),
        "checks": None if found["checks"] is None else json.loads(found["checks"]),
        "created_by": found["created_by"],
        "created_at": found["created_at"],
        "state": found["state"],
        "state_at": found["state_at"],
        # Where a version pulled from a registry came from (None for every other).
        "pulled": None if found.get("pulled") is None else json.loads(found["pulled"]),
    }


def _draft(row: Mapping[str, Any]) -> dict[str, Any]:
    """The transaction's own answer, including after a later state change."""
    return _row({**row, "state": DRAFT, "state_at": row["created_at"]})


def _check_source(source: str, parent: str | None, pulled: Mapping[str, Any] | None = None) -> None:
    if source not in SOURCES:
        raise ValueError(f"source is one of {', '.join(SOURCES)}")
    if (source == "edit") != (parent is not None):
        raise ValueError("an edit, and only an edit, names its parent")
    if (source == HUB) != (pulled is not None):
        raise ValueError("a version from a registry, and only one, records where it came from")


@dataclass(frozen=True)
class Prepared:
    """An agent's files as the store keeps them (those its digest covers), loaded on the bounded
    engine, listed by path, hash and size; what the validation found; and, read while its files
    were on disk, its declared datasets' checks."""

    agent: Agent
    kept: dict[str, bytes]
    listed: list[dict[str, Any]]
    problems: list[dict[str, str]]
    datasets: list[dict[str, Any]]


def _prepare(
    files: Mapping[str, bytes],
    origin: Origin = "store",
    *,
    original: tuple[bytes, str] | None = None,
) -> Prepared:
    """Refused (a `StoreError`, before anything is loaded) for a path that is not one inside an
    agent, no file the digest covers, or too many or too large files; then loaded (which refuses
    a covered file that holds a NUL byte, naming it: ADR-0034), validated and listed."""
    for path in files:
        _check_path(path)
    kept = {path: bytes(data) for path, data in files.items() if digest_covers(path)}
    if not kept:
        raise StoreError(f"no file of an agent: an {MANIFEST} and the files it names")
    if len(kept) > MAX_FILES:
        raise StoreError(f"more than {MAX_FILES} files", 413)
    large = sorted(path for path, data in kept.items() if len(data) > MAX_FILE_BYTES)
    if large:
        raise StoreError(f"{large[0]}: larger than {MAX_FILE_BYTES} bytes", 413)
    with _dataset_evidence():
        for data in kept.values():
            _improvement.check_agent_file(data)
    with tempfile.TemporaryDirectory(prefix="mendari-store-") as scratch:
        root = Path(scratch) / "agent"
        if original is None:
            _write(kept, root)
        else:
            # Check the actual bytes captured from disk, including missing files,
            # before replacing the manifest. A second read of the source can race.
            manifest, expected = original
            _write({**kept, MANIFEST: manifest}, root)
            try:
                unchanged = agent_digest(root) == expected
            except AgentValidationError:
                unchanged = False
            if not unchanged:
                raise StoreError("The served files changed. Check the source before copying.", 409)
            _write({MANIFEST: kept[MANIFEST]}, root)
        agent = _load(root, origin)
        from mendari.evals.validation import problems

        found = [problem.to_json() for problem in problems(agent)]
        datasets = _dataset_reports(agent)
    listed: list[dict[str, Any]] = [
        {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        for path, data in sorted(kept.items())
    ]
    return Prepared(agent, kept, listed, found, datasets)


def _dataset_reports(agent: Agent) -> list[dict[str, Any]]:
    """The dataset checks (`evals/dataset_checks.py`) of each dataset the agent declares that
    reads: ids and counts, never an input."""
    from mendari.evals import dataset_checks
    from mendari.evals.harness import declared_dataset

    reports = []
    for name in agent.manifest.evaluation.datasets:
        try:
            dataset = declared_dataset(agent, name)
        except Unavailable:
            raise
        except MendariError:
            continue
        reports.append(dataset_checks.check(agent, dataset).data)
    return reports


def _reserved(namespace: str) -> bool:
    """A namespace no store agent takes: each of `STORE_RESERVED`, and any name that starts with
    one and a dash, as the registry reserves them (`hub/registry.py`)."""
    return any(namespace == held or namespace.startswith(f"{held}-") for held in STORE_RESERVED)


# Each daily store quota (`MENDARI_ORG_DAILY_LIMITS`): its `store_usage` column, and what it
# counts, as a refusal names it.
_DAILY = {"store_uploads": ("uploads", "versions"), "store_datasets": ("datasets", "datasets")}
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def _dataset_shown(row: Mapping[str, Any]) -> dict[str, Any]:
    shown = {
        "id": row["id"],
        "name": row["name"],
        "state": row["state"],
        "created_at": row["created_at"],
    }
    return {
        **shown,
        "kind": row["kind"],
        "agent_id": row["agent_id"],
        "digest": row["digest"],
        "sha256": row["sha256"],
        "cases": int(row["cases"]),
        "sealed": bool(int(row["sealed"])),
        "report": json.loads(row["report"]),
        "created_by": row["created_by"],
    }


class PhiRejected(StoreError):
    """An upload refused for what reads as a person's details: `report` is the detector's
    (`mendari.phi-check/1`: kinds, files, lines and counts, never a value)."""

    def __init__(self, report: dict[str, Any]):
        self.report = report
        counts = ", ".join(f"{kind} {n}" for kind, n in report["counts"].items())
        super().__init__(
            f"refused: files hold what reads as a person's details ({counts}); use synthetic "
            "data only",
            422,
        )


class AgentStore:
    """The agent stores of every organization, over an `AuditStore` (its database and chain)."""

    def __init__(self, store: AuditStore, *, scratch: Path | None = None) -> None:
        self.store = store
        # This process's scratch directory for loaded versions (`load`), made on first use.
        self._scratch = scratch
        self._lock = threading.Lock()
        self._building: dict[str, threading.Lock] = {}
        self._cache: OrderedDict[str, tuple[Agent, int]] = OrderedDict()

    # -- writes ---------------------------------------------------------------------------------

    def put(
        self,
        org: str,
        files: Mapping[str, bytes],
        *,
        by: str,
        source: str,
        parent: str | None = None,
        copied_from: Mapping[str, str] | None = None,
    ) -> Stored:
        """A new draft version of `org` from an agent's files (path under its root -> content):
        loaded as origin `store`, keyed by the digest that load hashed, validated, chained
        `store_version.created`. Files outside the digest are dropped first. Refused (a
        `StoreError`, nothing written) when the agent does not load, `org` holds this digest
        already, `parent` is not one of `org`'s versions it may build on, or a limit or quota is
        passed. The checks of an upload (PHI, namespace) are `admit`'s."""
        org, by = _org(org), _actor(by)
        _check_source(source, parent)
        self._refuse_over_quota(org, "store_uploads")
        ready = _prepare(files)
        return self._insert(
            org,
            ready.agent,
            ready.kept,
            ready.listed,
            ready.problems,
            by=by,
            source=source,
            parent=parent,
            copied_from=copied_from,
        )

    def admit(
        self,
        org: str,
        files: Mapping[str, bytes],
        *,
        by: str,
        source: str,
        parent: str | None = None,
        copied_from: Mapping[str, str] | None = None,
        claimed: Callable[[str, str], bool] | None = None,
        expect_digest: str | None = None,
        expect_version: tuple[str, str] | None = None,
        pulled: Mapping[str, Any] | None = None,
        author_key: str | None = None,
        original_manifest: bytes | None = None,
        pull: PullReservation | None = None,
        lease: upload_lease.Lease | None = None,
    ) -> Stored:
        """A new version of `org` that passed every check an upload, a copy or an edit passes,
        in this order, before staging files (LP-20f): no file reads as a person's details
        (`core/phi_detect.py`; `PhiRejected`, with the report: kinds, files and lines, never a
        value); the agent loads on the bounded engine; its namespace is `org`'s
        (`claimed(org, namespace)` may allow one more, an approved registry claim) and never a
        reserved one; it is the agent `expect_digest` names, if one does; then the validation
        and dataset checks, recorded with it.

        A version from a registry (`source` `hub`, with `pulled`: where it came from, which
        `admit_pulled` gives) passes the same checks with two differences: it loads as an agent
        from a registry, and it keeps its publisher's id, whatever the organization is called.
        `expect_version` checks the fetched or renamed id and version. A copy also
        supplies the original manifest to check the source digest before renaming."""
        from mendari.core import phi_detect

        org, by = _org(org), _actor(by)
        _check_source(source, parent, pulled)
        claim = idempotency.claimed(store_admin.CREATED)
        if claim is not None and (claim.scope.org, claim.scope.principal) != (org, by):
            raise StoreError("The original person and organization are required.", 403)
        if source == HUB and claim is not None and (pull is None or pull.claim is not claim):
            raise StoreError("The original registry reservation is required.", 409)
        self._refuse_over_quota(org, "store_uploads")
        for path in files:
            _check_path(path)
        found = phi_detect.detect_files({p: d for p, d in files.items() if digest_covers(p)})
        if phi_detect.rejects(found):
            raise PhiRejected(found.to_json())
        original = (
            (original_manifest, copied_from["digest"])
            if original_manifest is not None and copied_from is not None
            else None
        )
        ready = _prepare(files, HUB if source == HUB else "store", original=original)
        agent = ready.agent
        namespace = agent.id.partition("/")[0]
        if source != HUB and (
            _reserved(namespace)
            or (namespace != org and not (claimed is not None and claimed(org, namespace)))
        ):
            raise StoreError(
                f"an agent in this organization's store is named {org}/<name>: {agent.id!r} is "
                "not (a copy is renamed on the way in)"
            )
        if expect_digest is not None and agent.digest != expect_digest:
            raise StoreError("the archive's files are not the agent its manifest names")
        if expect_version is not None and (agent.id, agent.version) != expect_version:
            raise StoreError("the archive's files are not the agent and version it names")
        checks: dict[str, Any] = {
            "phi": {"files": found.files, "findings": len(found.findings)},
            "datasets": ready.datasets,
        }
        return self._insert(
            org,
            agent,
            ready.kept,
            ready.listed,
            ready.problems,
            by=by,
            source=source,
            parent=parent,
            copied_from=copied_from,
            checks=checks,
            pulled=pulled,
            author_key=author_key,
            claim=claim,
            pull=pull,
            lease=lease,
        )

    def admit_pulled(
        self,
        org: str,
        fetched: Fetched,
        *,
        by: str,
        served_ids: Iterable[str] = (),
        pull: PullReservation | None = None,
    ) -> Stored:
        """A version `hub/client.py` `fetch` verified (its archive's SHA-256 against the
        registry's record, its signature by a key of its namespace, the registry's
        counter-signature where it signs), kept as a draft of `org` (source `hub`) with the
        record of where it came from, after every check `admit` makes. Refused, with nothing
        written, when:

        - its registry recalled it (a recall only ever stops an agent: one is never added to
          start it), or the registry's record and the signed manifest name different digests;
        - this deployment serves that agent's id from its own files (a store version never
          replaces one, so it could never be promoted);
        - it holds a site's cases (`archive.refuse_site_cases`), as a registry refuses one;
        - or any check of `admit` fails: files that read as a person's details, an agent that
          does not load on the engine it would run on, a digest, id or version that is not the
          signed one, a limit or a quota passed."""
        from mendari.hub import archive

        recall = fetched.meta.get("yank")
        if isinstance(recall, Mapping):
            stated = recall.get("severity")
            severity = stated if stated in RECALL_SEVERITIES else "unknown"
            raise StoreError(
                f"{fetched.agent_id}@{fetched.version} was recalled by its registry (severity: "
                f"{severity}): a recalled version is not added",
                409,
            )
        signed = fetched.verified.manifest.get("digest")
        if not isinstance(signed, str) or signed != fetched.meta.get("digest"):
            raise StoreError("the archive is not the build the registry recorded")
        if pull is not None and (
            (fetched.agent_id, fetched.version) != (pull.agent_id, pull.version)
            or fetched.origin.get("registry") != pull.registry
            or fetched.origin.get("namespace") != fetched.agent_id.partition("/")[0]
            or any(
                fetched.origin.get(field) != fetched.meta.get(field)
                for field in ("digest", "key_id", "archive_sha256")
            )
            or fetched.verified.sha256 != fetched.meta.get("archive_sha256")
            or fetched.verified.key_id != fetched.meta.get("key_id")
            or store_admin.pull_selection(pull.claim, fetched.agent_id, fetched.meta)
            != pull.claim.ids
        ):
            raise StoreError("not added: the archive is not the selected registry build")
        if fetched.agent_id in set(served_ids):
            raise StoreError(
                f"this deployment serves {fetched.agent_id} from its own files: a version from "
                "a registry never replaces it",
                409,
            )
        try:
            archive.refuse_site_cases(fetched.verified.files)
        except HubError as error:
            raise StoreError(str(error)) from None
        return self.admit(
            org,
            fetched.verified.files,
            by=by,
            source=HUB,
            expect_digest=signed,
            expect_version=(fetched.agent_id, fetched.version),
            pulled=fetched.origin,
            pull=pull,
        )

    def refuse_before_adding(self, org: str) -> None:
        """Refused (a `StoreError`, 429) before a version is downloaded for `org`: it has added
        what its `store_uploads` quota allows today. `admit` checks it again."""
        org = _org(org)
        self._refuse_over_quota(org, "store_uploads")

    def _refuse_over_quota(self, org: str, metric: str, db: Any = None) -> None:
        """A `StoreError` (429) when `org` has added today what its `metric` quota allows
        (`store_uploads` versions, `store_datasets` datasets; `MENDARI_ORG_DAILY_LIMITS`, none
        unset); read in `db` when given. Checked before the costly load and checks, and again
        in the write's transaction, where parallel writes count too."""
        read = _quota_read(org, metric)
        if read is None:
            return
        if db is None:
            with self.store._db.session(exclusive=False) as session:
                used = session.all(read.sql, read.params)
        else:
            used = db.all(read.sql, read.params)
        _refused_quota(used, metric)

    def refuse_over_dataset_quota(self, org: str, adding: int = 0) -> None:
        """Refused (`StoreError`) before a dataset is read, parsed or built: 429 when `org` has
        added its `store_datasets` datasets today, 413 when `adding` bytes (what is known of its
        size before it is sealed, which only adds to it) would pass `MENDARI_STORE_ORG_BYTES`.
        `add_dataset` checks both again with the size as kept, in its write."""
        org = _org(org)
        self._refuse_over_quota(org, "store_datasets")
        if adding:
            with self.store._db.session(exclusive=False) as db:
                self._refuse_over_bytes(db, org, adding, self._org_shas(db, org))

    def _refuse_over_bytes(self, db: Any, org: str, adding: int, held: set[str]) -> None:
        """A `StoreError` (413) when `org`'s store would keep more than
        `settings.store_org_bytes()` with `adding` more bytes: the files its versions hold
        (`held`, by SHA-256, each counted once) and its datasets as kept."""
        from mendari import settings

        allowed = settings.store_org_bytes()
        files = sum(
            int(row["size"])
            for row in db.all("SELECT sha256, size FROM store_files")
            if str(row["sha256"]) in held
        )
        datasets = db.one(
            "SELECT COALESCE(SUM(COALESCE(size, LENGTH(data))), 0) AS n FROM store_datasets "
            "WHERE org = ?",
            (org,),
        )
        if files + int(datasets["n"] if datasets else 0) + adding > allowed:
            raise StorageFull(
                f"this organization's store would hold more than {allowed} bytes of files and "
                "datasets (MENDARI_STORE_ORG_BYTES)",
                413,
            )

    def _insert(
        self,
        org: str,
        agent: Agent,
        kept: Mapping[str, bytes],
        listed: list[dict[str, Any]],
        validation: list[dict[str, str]],
        *,
        by: str,
        source: str,
        parent: str | None,
        copied_from: Mapping[str, str] | None,
        checks: Mapping[str, Any] | None = None,
        pulled: Mapping[str, Any] | None = None,
        author_key: str | None = None,
        claim: idempotency.Claim | None = None,
        pull: PullReservation | None = None,
        lease: upload_lease.Lease | None = None,
    ) -> Stored:
        by_sha = {item["sha256"]: kept[item["path"]] for item in listed}
        # Every check that can refuse it, on a reader, before any byte is written: a request
        # refused by one leaves nothing, however often it is sent (ADR-0038, point 6).
        with self.store._db.session(exclusive=False) as db:
            self._refuse_existing(db, org, agent.digest, parent)
            self._refuse_over_quota(org, "store_uploads", db)
            held = self._org_shas(db, org)
            new = {sha: len(data) for sha, data in by_sha.items() if sha not in held}
            self._refuse_over_bytes(db, org, sum(new.values()), held)
            present = _present(db, by_sha)
        # The files, content-addressed, before the chain's lock, in a transaction of their own;
        # the version's session finds them there, and writes again those a purge took
        # meanwhile. A purge removes its files in parts, each its own session, and a file is in
        # one part only, so one purge can take the version's files between several of its
        # sessions but each file once: the session is tried again while each try finds missing
        # only files no earlier try did (`lost`), and a file lost twice is `StoreBusy`.
        version_id = claim.ids[0] if claim is not None else str(uuid.uuid4())
        self._keep_files({sha: data for sha, data in by_sha.items() if sha not in present})
        # The version's row and its event, under the chain's lock: the checks that can change
        # meanwhile made again (its digest, its parent, the day's upload quota: each keyed), and
        # its files found by their keys, `_FilesGone` (rolled back) for one a purge removed. The
        # byte quota is the reader's, above: exact up to the organization's own uploads in
        # flight at once (docs/operations/agent-store.md).
        new_bytes = sum(new.values())
        lost: set[str] = set()
        for _ in range(len(by_sha) + 1):
            try:
                day = clock.today().isoformat()
                quota = _quota_read(org, "store_uploads")
                reads = [
                    *_existing_reads(org, agent.digest, parent),
                    *([] if quota is None else [quota]),
                    _present_read(by_sha),
                ]
                if author_key is not None:
                    reads.append(
                        Read(
                            "SELECT id FROM store_keys WHERE org = ? AND key_id = ? "
                            "AND revoked_at IS NULL",
                            (org, author_key),
                        )
                    )
                if pull is not None:
                    reads.append(pull.admission())
                if lease is not None:
                    if lease.org != org or source != "upload" or pull is not None:
                        raise StoreError("the upload does not match this request", 409)
                    reads.append(lease.read())
                # Its digest, its parent, the day's upload quota and its files, each keyed, in
                # the opening; the version, the day's usage and its event in one write sent with
                # its COMMIT (ADR-0038).
                with self.store._db.session(exclusive=True, reads=reads) as db:
                    found = db.found
                    if lease is not None:
                        lease.check(found[-1])
                        found = found[:-1]
                    if pull is not None:
                        pull.check_author(found[-1])
                        found = found[:-1]
                    if author_key is not None:
                        if not found[-1]:
                            raise StoreError("the archive's author key is no longer trusted")
                        found = found[:-1]
                    _refused_existing(found, agent.digest, parent)
                    if quota is not None:
                        _refused_quota(found[-2], "store_uploads")
                    gone = set(by_sha) - {str(row["sha256"]) for row in found[-1]}
                    if gone:
                        raise _FilesGone(gone)
                    now = _now()
                    row = {
                        "id": version_id,
                        "org": org,
                        "digest": agent.digest,
                        "agent_id": agent.id,
                        "version": agent.version,
                        "files": _canonical(listed),
                        "parent_digest": parent,
                        "source": source,
                        "copied_from": None
                        if copied_from is None
                        else _canonical(dict(copied_from)),
                        "validation": _canonical(validation),
                        "checks": None if checks is None else _canonical(dict(checks)),
                        "created_by": by,
                        "created_at": now,
                    }
                    if (
                        pulled is not None
                    ):  # a version from a registry: where it came from, hashed too
                        row["pulled"] = _canonical(dict(pulled))
                    state = DRAFT
                    payload: dict[str, Any] = {
                        "digest": agent.digest,
                        "agent": agent.id,
                        "version": agent.version,
                        "source": source,
                        "parent": parent,
                        "by": by,
                        "valid": not validation,
                        "version_sha256": store_version_sha256(row),
                    }
                    if (
                        pulled is not None
                    ):  # which registry, signing key and archive it was verified as
                        payload["pulled"] = {
                            name: pulled.get(name)
                            for name in (
                                "registry",
                                "namespace",
                                "key_id",
                                "archive_sha256",
                                "accepted",
                            )
                        }
                    chained = self.store._bound(payload, org)
                    (event,) = self.store._append_many(
                        db, "store_version.created", [(f"store_version:{version_id}", chained)]
                    )
                    store_admin.commit_version(
                        db,
                        claim,
                        event,
                        [
                            Insert(
                                "store_versions",
                                (*row, "state", "state_at"),
                                ((*row.values(), state, now),),
                            ),
                            Insert(
                                "store_usage",
                                ("org", "day", "uploads", "bytes"),
                                ((org, day, 1, new_bytes),),
                                "ON CONFLICT (org, day) DO UPDATE SET "
                                "uploads = store_usage.uploads + 1, "
                                "bytes = store_usage.bytes + excluded.bytes",
                            ),
                        ],
                        lease=lease,
                    )
                return Stored(
                    version_id,
                    org,
                    agent.digest,
                    agent.id,
                    agent.version,
                    state,
                    not validation,
                    _draft(row),
                )
            except _FilesGone as gone:
                if gone.shas & lost:
                    raise StoreBusy(
                        "lock",
                        "the database is busy: the version's files were removed twice as it was "
                        "kept (a purge ran meanwhile)",
                    ) from None
                lost |= gone.shas
                self._keep_files({sha: by_sha[sha] for sha in gone.shas})
        # Each try past the first lost a file no earlier one did, so by the last every file was.
        raise AssertionError("unreachable")  # pragma: no cover

    def _keep_files(self, files: Mapping[str, bytes]) -> None:
        """Keep `files` (by SHA-256) in `store_files`, each once, before the chain's lock: an
        unchained transaction of its own (ADR-0038, point 6), its one insert sent with its
        `COMMIT` in one round trip (invariant W's (d): no client holds a file's row), a file kept
        already left as it is (its count not held: another upload may have kept it)."""
        if not files:
            return
        rows = tuple((sha, len(data), data) for sha, data in files.items())
        with repeatable(), self.store._db.unchained() as db:
            insert = Insert(
                "store_files",
                ("sha256", "size", "data"),
                rows,
                "ON CONFLICT (sha256) DO NOTHING",
                guard=True,
            )
            db.commit_with([insert], "")

    def _refuse_existing(self, db: Any, org: str, digest: str, parent: str | None) -> None:
        """A `StoreError` when `org` holds `digest` already (409), or `parent` is not a version
        of `org`'s that one may build on; read in `db`."""
        reads = _existing_reads(org, digest, parent)
        _refused_existing([db.all(read.sql, read.params) for read in reads], digest, parent)

    def _org_shas(self, db: Any, org: str) -> set[str]:
        held: set[str] = set()
        for row in db.all("SELECT files FROM store_versions WHERE org = ?", (org,)):
            held.update(item["sha256"] for item in json.loads(row["files"]))
        return held

    def replay_admin(self, key: KeyRow) -> Replay | None:
        """The original answer to one of the store's administrative writes."""
        if key.result_kind in (store_admin.IMPROVEMENT, store_admin.DATASET):
            try:
                return store_admin.dataset_receipt(self.store, key, self.dataset)
            except StoreError:
                return None
        return store_admin.replay(self.store, key)

    def replay_version(self, key: KeyRow, source: str) -> dict[str, Any] | None:
        """The initial draft for this exact admission, even if its files were purged."""
        row = store_admin.created_version(self.store, key, source)
        return _draft(row) if row is not None else None

    def withdraw(
        self, org: str, digest: str, *, by: str, reason: str | None = None
    ) -> dict[str, Any]:
        """Withdraw a draft, one chained event: its row and events stay, its files are freed
        `PURGE_AFTER_DAYS` later (`purge`)."""
        org, by = _org(org), _actor(by)
        if reason is not None:
            reason = " ".join(reason.split())
            if not reason or len(reason) > MAX_REASON_CHARS:
                raise StoreError(f"a reason is one line of 1 to {MAX_REASON_CHARS} characters")
        claim = self.store.keyed("store_version.withdrawn")
        version = Read(
            "SELECT id, state AS version_state FROM store_versions WHERE org = ? AND digest = ?",
            (org, digest),
        )
        # The version in the opening; its state and its event in one write sent with its
        # COMMIT (ADR-0038).
        with self.store._db.session(
            exclusive=True, reads=[self.store.key_lookup(claim, version)]
        ) as db:
            (rows,) = db.found
            if claim is not None:
                claim.check_opening(rows[0])
            if not rows or rows[0]["id"] is None:
                raise StoreError("no such version in this organization's store", 404)
            found = rows[0]
            if found["version_state"] != DRAFT:
                raise StoreError(f"version {digest} is {found['version_state']}", 409)
            now = _now()
            payload: dict[str, Any] = {"digest": digest, "by": by}
            if reason is not None:
                payload["reason"] = reason
            chained = self.store._bound(payload, org)
            (event,) = self.store._append_many(
                db, "store_version.withdrawn", [(f"store_version:{found['id']}", chained)]
            )
            moved = _states(((found["id"], WITHDRAWN, now),))
            answer = {"org": org, "digest": digest, "state": WITHDRAWN, "state_at": now}
            store_admin.commit(self.store, db, claim, event, [moved], answer)
        self._forget(digest)
        return answer

    def purge(self, *, now: datetime | None = None, orphans: bool = False) -> int:
        """Remove each kept file that no version holds but one withdrawn more than
        `PURGE_AFTER_DAYS` ago; how many were removed. The rows and events stay. With `orphans`,
        only the files no version names at all (the scheduled retention job's part, ADR-0038
        point 6: what a request refused under the chain's lock, or a process that died, left
        after its files were kept before the lock), never a withdrawn version's, whose
        `PURGE_AFTER_DAYS` stays the operator's (`mendari store purge`). Each part is exclusive:
        a version's session runs whole before or after it, and finds a file it took missing
        (`_insert`, which keeps it again; a file is in one part, so taken once a purge).

        Its candidates are read outside the chain's lock, on a reader, in one snapshot with the
        chain's last `seq` (`_purge_candidates`: a scan of every version and file, which grows
        with the deployment's data). They are removed `PURGE_BATCH` at a time, each part in a
        session whose opening confirms it by keys (ADR-0038, batch 5): which of its files are
        still kept, and the files of every version made since the scan (each version chains
        `store_version.created`, so they are the versions those events past that `seq` name); a
        file one of them holds stays. Each part is one write sent with its COMMIT."""
        moment = now or clock.utc_now()
        if moment.utcoffset() is None:
            moment = moment.replace(tzinfo=UTC)
        cutoff = moment.astimezone(UTC) - timedelta(days=PURGE_AFTER_DAYS)
        candidates, seen = self._purge_candidates(cutoff, orphans)
        removed = 0
        for start in range(0, len(candidates), PURGE_BATCH):
            part = candidates[start : start + PURGE_BATCH]
            reads = [
                _present_read(part),
                Read(
                    "SELECT v.files FROM audit_events e JOIN store_versions v "
                    "ON v.id = substr(e.decision_id, 15) WHERE e.seq > ? AND e.event = ?",
                    (seen, "store_version.created"),
                ),
            ]
            with self.store._db.session(exclusive=True, reads=reads) as db:
                present, made = db.found
                needed = {item["sha256"] for row in made for item in json.loads(row["files"])}
                gone = sorted({str(row["sha256"]) for row in present} - needed)
                if gone:
                    keys = tuple((sha,) for sha in gone)
                    db.commit_with([Delete("store_files", ("sha256",), keys)], "")
            removed += len(gone)
        return removed

    def _purge_candidates(self, cutoff: datetime, orphans: bool) -> tuple[list[str], int]:
        """The files `purge` would remove, read on a reader in one snapshot, sorted, with the
        chain's last `seq` in that snapshot: a version made after it chains its event past that
        `seq` (the chain's lock orders them), which each part's opening reads."""
        with self.store._db.snapshot(long=True) as db:
            seen = db.one("SELECT COALESCE(MAX(seq), 0) AS seq FROM audit_events")
            needed: set[str] = set()
            for row in db.all("SELECT files, state, state_at FROM store_versions"):
                if (
                    not orphans
                    and row["state"] == WITHDRAWN
                    and clock.before(row["state_at"], cutoff)
                ):
                    continue
                needed.update(item["sha256"] for item in json.loads(row["files"]))
            gone = sorted(
                str(row["sha256"])
                for row in db.all("SELECT sha256 FROM store_files")
                if str(row["sha256"]) not in needed
            )
        return gone, int(seen["seq"]) if seen else 0

    # -- reads ----------------------------------------------------------------------------------

    def versions(self, org: str, agent_id: str | None = None) -> list[dict[str, Any]]:
        """`org`'s versions (of `agent_id`, if named), newest first; never another
        organization's."""
        org = _org(org)
        where, params = "org = ?", [org]
        if agent_id is not None:
            where, params = f"{where} AND agent_id = ?", [org, agent_id]
        with self.store._db.session(exclusive=False) as db:
            rows = db.all(
                f"SELECT * FROM store_versions WHERE {where} ORDER BY created_at DESC, id",
                tuple(params),
            )
        return [_row(row) for row in rows]

    def version(self, org: str, digest: str) -> dict[str, Any]:
        """One of `org`'s versions; a `StoreError` (404) for one it does not hold."""
        org = _org(org)
        with self.store._db.session(exclusive=False) as db:
            found = db.one(
                "SELECT * FROM store_versions WHERE org = ? AND digest = ?", (org, digest)
            )
        if found is None:
            raise StoreError("no such version in this organization's store", 404)
        return _row(found)

    def files(self, org: str, digest: str) -> dict[str, bytes]:
        """One of `org`'s versions' files, by path, from the database."""
        listed = self.version(org, digest)["files"]
        with self.store._db.session(exclusive=False) as db:
            blobs = {}
            for item in listed:
                row = db.one("SELECT data FROM store_files WHERE sha256 = ?", (item["sha256"],))
                if row is None:
                    raise StoreError(f"version {digest}'s files are no longer kept", 410)
                blobs[item["path"]] = bytes(row["data"])
        for item in listed:
            if hashlib.sha256(blobs[item["path"]]).hexdigest() != item["sha256"]:
                raise StoreError(f"version {digest}: a stored file does not match its hash", 500)
            with _dataset_evidence():
                _improvement.check_agent_file(blobs[item["path"]])
        return blobs

    def load(self, org: str, digest: str) -> Agent:
        """One of `org`'s versions as an `Agent` of origin `store`: written from the database to
        this process's scratch directory on its first use, its digest checked, and kept in a
        cache bounded in count and bytes. A request that asks while it is built waits for that
        build and never starts a second. Each organization's version is built and kept for that
        organization alone (ADR-0034), so two organizations' versions that share a digest each
        load their own; a version pulled from a registry is an `Agent` of origin `hub` that
        carries where it came from (`Agent.origin_record`, the database's)."""
        row = self.version(org, digest)  # `org` holds it, whoever else does
        # From here on the digest is the one the store holds (`agent_digest` computed it), never
        # the caller's text: the scratch folder below is named by it.
        digest = str(row["digest"])
        pulled = row["pulled"] if row["source"] == HUB else None
        key = f"{digest}@{org}"
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None and cached[0].root.is_dir():
                self._cache.move_to_end(key)
                return cached[0]
            building = self._building.setdefault(key, threading.Lock())
        with building:
            with self._lock:
                cached = self._cache.get(key)
                if cached is not None and cached[0].root.is_dir():
                    return cached[0]
            root = self._scratch_dir() / digest.replace(":", "-") / uuid.uuid4().hex
            try:
                files = self.files(org, digest)
                _write(files, root)
                agent = _load(root, "store" if pulled is None else HUB)
                if agent.digest != digest:
                    raise StoreError(f"version {digest}'s files hash to {agent.digest}", 500)
                if pulled is not None:
                    agent = replace(
                        agent,
                        origin_record=dict(pulled),
                        cache_pins=None,
                        registry_withdrawn=_OrgWithdrawals(self.store, org),
                    )
            except BaseException:
                shutil.rmtree(root, ignore_errors=True)
                with self._lock:
                    self._building.pop(key, None)
                raise
            size = sum(len(data) for data in files.values())
            with self._lock:
                self._cache[key] = (agent, size)
                self._building.pop(key, None)
                self._evict()
        return agent

    def card(self, org: str, digest: str) -> str:
        """The version's Decision Card, rendered here from its files (`card.card_of`): nothing
        uploaded about it is shown."""
        from mendari.core.card import card_of

        return card_of(self.load(org, digest))

    def _scratch_dir(self) -> Path:
        with self._lock:
            if self._scratch is None:
                self._scratch = Path(tempfile.mkdtemp(prefix="mendari-store-"))
            scratch = self._scratch
        scratch.mkdir(parents=True, exist_ok=True)
        return scratch

    def _evict(self) -> None:
        """Called under the lock: drop the least recently used versions past the bounds,
        never evicting the sole entry just inserted."""
        while len(self._cache) > 1 and (
            len(self._cache) > CACHE_VERSIONS
            or sum(size for _, size in self._cache.values()) > CACHE_BYTES
        ):
            _, (agent, _) = self._cache.popitem(last=False)
            shutil.rmtree(agent.root, ignore_errors=True)

    def _forget(self, digest: str) -> None:
        """Drop a version's built copies: each organization's own (`load`)."""
        with self._lock:
            keys = [key for key in self._cache if key.startswith(f"{digest}@")]
            dropped = [self._cache.pop(key) for key in keys]
        for agent, _ in dropped:
            shutil.rmtree(agent.root, ignore_errors=True)

    # -- authors' keys (LP-20f) -----------------------------------------------------------------

    def add_key(self, org: str, public_pem: str, *, by: str) -> dict[str, Any]:
        """Register an author's Ed25519 public key (PEM) for `org`'s store: an upload must be
        signed by one of `org`'s keys that is not revoked. Chained `store_key.added`."""
        from mendari.errors import HubError
        from mendari.hub import archive

        org, by = _org(org), _actor(by)
        try:
            key = archive.load_public_key(public_pem.encode())
        except (HubError, ValueError, UnicodeError):
            raise StoreError("not an Ed25519 public key in PEM") from None
        key_id = archive.key_id(key)
        pem = archive.public_pem(key).decode()
        claim = self.store.keyed("store_key.added")
        count = Read(
            "SELECT COUNT(*) AS n FROM store_keys WHERE org = ? AND revoked_at IS NULL", (org,)
        )
        reads = [
            Read("SELECT id FROM store_keys WHERE org = ? AND key_id = ?", (org, key_id)),
            self.store.key_lookup(claim, count),
        ]
        # The key and the organization's count of keys in force in the opening; the key and its
        # event in one write sent with its COMMIT (ADR-0038).
        with self.store._db.session(exclusive=True, reads=reads) as db:
            held, live = db.found
            if claim is not None:
                claim.check_opening(live[0])
            if held:
                raise StoreError(f"key {key_id} is registered already", 409)
            if int(live[0]["n"]) >= MAX_KEYS:
                raise StoreError(f"an organization's store has {MAX_KEYS} keys at most", 409)
            row_id, now = str(uuid.uuid4()), _now()
            chained = self.store._bound({"key_id": key_id, "by": by}, org)
            (event,) = self.store._append_many(
                db, "store_key.added", [(f"store_key:{row_id}", chained)]
            )
            columns = ("id", "org", "key_id", "public_pem", "added_by", "added_at")
            added = Insert("store_keys", columns, ((row_id, org, key_id, pem, by, now),))
            answer = {"key_id": key_id, "added_by": by, "added_at": now, "revoked_at": None}
            store_admin.commit(self.store, db, claim, event, [added], answer)
        return answer

    def revoke_key(self, org: str, key_id: str, *, by: str) -> dict[str, Any]:
        """Revoke one of `org`'s author keys: no upload signed by it is taken from now on (the
        versions it signed stay). Chained `store_key.revoked`."""
        org, by = _org(org), _actor(by)
        claim = self.store.keyed("store_key.revoked")
        key = Read(
            "SELECT id, revoked_at FROM store_keys WHERE org = ? AND key_id = ?", (org, key_id)
        )
        with self.store._db.session(
            exclusive=True, reads=[self.store.key_lookup(claim, key)]
        ) as db:
            (rows,) = db.found
            if claim is not None:
                claim.check_opening(rows[0])
            if not rows or rows[0]["id"] is None:
                raise StoreError("no such key in this organization's store", 404)
            found = rows[0]
            if found["revoked_at"] is not None:
                raise StoreError(f"key {key_id} is revoked already", 409)
            now = _now()
            chained = self.store._bound({"key_id": key_id, "by": by}, org)
            (event,) = self.store._append_many(
                db, "store_key.revoked", [(f"store_key:{found['id']}", chained)]
            )
            revoked = Update("store_keys", ("id",), ("revoked_at",), ((found["id"], now),))
            answer = {"key_id": key_id, "revoked_at": now}
            store_admin.commit(self.store, db, claim, event, [revoked], answer)
        return answer

    def keys(self, org: str) -> list[dict[str, Any]]:
        """`org`'s author keys, oldest first: id, who added it and when, and when revoked."""
        org = _org(org)
        with self.store._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT key_id, added_by, added_at, revoked_at FROM store_keys WHERE org = ? "
                "ORDER BY added_at, key_id",
                (org,),
            )
        return [dict(row) for row in rows]

    def trusted(self, org: str) -> dict[str, Any]:
        """`org`'s keys that are not revoked, by key id, as `archive.verify` takes them."""
        from mendari.hub import archive

        org = _org(org)
        with self.store._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT key_id, public_pem FROM store_keys WHERE org = ? AND revoked_at IS NULL",
                (org,),
            )
        return {
            str(row["key_id"]): archive.load_public_key(str(row["public_pem"]).encode())
            for row in rows
        }

    # -- an archive in parts (LP-20f) -----------------------------------------------------------

    def begin_upload(self, org: str, *, by: str, size: int, sha256: str) -> dict[str, Any]:
        """Start an archive of `size` bytes with this SHA-256 sent in parts, each under the
        engine's body limit. At most `MAX_PENDING_UPLOADS` an organization at once; one left a
        day is dropped."""
        from mendari import settings

        org, by = _org(org), _actor(by)
        limit = settings.store_max_archive_bytes()
        if not 0 < size <= limit:
            raise StoreError(
                f"an archive is 1 to {limit} bytes (MENDARI_STORE_MAX_ARCHIVE_BYTES)", 413
            )
        if len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
            raise StoreError("sha256 is 64 lower-case hexadecimal digits")
        claim = self.store.keyed(store_admin.BEGUN)
        # An unchained transaction (ADR-0038, point 5, release N+2: notes/plans/e3-completion.md,
        # batch 3c), alone with the organization's uploads (`alone`: their count is over rows no
        # row lock holds, so two begun at once would both find room), its name's lock waited
        # for, the chain's never taken. 0.4.1 beside it takes the chain's lock and only tries the
        # same name, so it never waits behind this one holding the chain's. In the opening the
        # uploads left a day (at most `STALE_BATCH` a call), locked, and the organization's
        # uploads under way; then the parts of exactly the uploads it locked (one order: the
        # organization, its uploads, their parts), a lock it may wait for (`after`); its writes
        # its last step, sent with COMMIT.
        reads = [
            upload_lease.sweep(self.store, STALE_BATCH),
            upload_lease.pending(self.store, org),
            *self.store.key_reads(claim),
        ]
        with self.store._db.unchained(reads, alone=f"store_uploads:{org}", after=1) as db:
            dropped, pending = db.found[:2]
            if claim is not None:
                claim.check_opening(db.found[-1][0])
            if int(pending[0]["n"]) >= MAX_PENDING_UPLOADS:
                raise StoreError(
                    f"this organization has {MAX_PENDING_UPLOADS} uploads under way: finish one",
                    429,
                )
            parts = _parts_of(db, dropped)
            upload_id, now = upload_lease.new_id(), pending[0]["stamp"]
            result = {"upload": upload_id, "size": size, "sha256": sha256, "created_at": now}
            store_admin.commit_upload(
                self.store,
                db,
                claim,
                [
                    *_dropped(dropped, parts),
                    Insert(
                        "store_uploads",
                        ("id", "org", "created_by", "size", "sha256", "created_at"),
                        ((upload_id, org, by, size, sha256, now),),
                    ),
                ],
                result,
            )
        return result

    def _upload(self, db: Any, org: str, upload_id: str) -> Any:
        found = db.one(
            "SELECT id, size, sha256 FROM store_uploads WHERE id = ? AND org = ?", (upload_id, org)
        )
        if found is None:
            raise StoreError("no such upload under way in this organization", 404)
        return found

    def add_part(self, org: str, upload_id: str, n: int, data: bytes) -> dict[str, Any]:
        """Part `n` (from 0) of an upload under way; a part sent again replaces it. Refused past
        the archive's declared size."""
        org = _org(org)
        if not 0 <= n < MAX_PARTS:
            raise StoreError(f"a part's number is 0 to {MAX_PARTS - 1}")
        if not data:
            raise StoreError("a part holds at least one byte")
        claim = self.store.keyed(store_admin.PART)
        # An unchained transaction (ADR-0038, point 5, release N+1): the upload's row locked
        # first (the parent, then its parts: one order), so the parts' size read after it is
        # the size its write adds to: no other part of it is written meanwhile. Release N took
        # the same row `NOWAIT` under the chain's lock; this one waits for it, the lock's bound
        # at most, and holds no lock of the chain's.
        reads = [
            Read(
                "SELECT u.id,u.size,u.sha256 FROM store_uploads u "
                f"WHERE u.id=? AND u.org=? AND {upload_lease.lifetime(self.store)}",
                (upload_id, org),
                lock=True,
            ),
            Read(
                "SELECT COALESCE(SUM(LENGTH(data)), 0) AS n FROM store_upload_parts "
                "WHERE upload_id = ? AND n <> ?",
                (upload_id, n),
            ),
            upload_lease.observe(self.store, org, upload_id),
            *self.store.key_reads(claim),
        ]
        with self.store._db.unchained(reads) as db:
            found, others = db.found[:2]
            if claim is not None:
                claim.check_opening(db.found[-1][0])
            if (
                not found
                or not upload_lease.issued(upload_id)
                or not upload_lease.available(db.found[2][0])
            ):
                raise StoreError("no such upload under way in this organization", 404)
            received = int(others[0]["n"]) + len(data)
            if received > int(found[0]["size"]):
                raise StoreError("the parts are larger than the archive's declared size", 413)
            # A part sent again replaces it: one upsert of its key.
            result = {"upload": upload_id, "part": n, "received": received}
            store_admin.commit_upload(
                self.store,
                db,
                claim,
                [
                    Insert(
                        "store_upload_parts",
                        ("upload_id", "n", "data"),
                        ((upload_id, n, data),),
                        "ON CONFLICT (upload_id, n) DO UPDATE SET data = excluded.data",
                    )
                ],
                result,
            )
        return result

    def claim_upload(
        self, org: str, upload_id: str, claim: idempotency.Claim | None
    ) -> upload_lease.Lease:
        lease = upload_lease.reserve(self.store, _org(org), upload_id, claim)
        if lease is None:
            raise StoreError("no such upload under way in this organization", 404)
        return lease

    def uploaded(self, org: str, upload_id: str) -> bytes:
        """The archive an upload's parts make, joined in order and checked against its declared
        size and SHA-256. The upload stays until `finish_upload`: a version made of it that a
        busy store did not keep is made again from the same parts (ADR-0029)."""
        org = _org(org)
        with self.store._db.session(exclusive=False) as db:
            found = self._upload(db, org, upload_id)
            parts = db.all(
                "SELECT n, data FROM store_upload_parts WHERE upload_id = ? ORDER BY n",
                (upload_id,),
            )
        if [int(part["n"]) for part in parts] != list(range(len(parts))):
            raise StoreError("a part is missing: parts are numbered from 0 with none left out")
        data = b"".join(bytes(part["data"]) for part in parts)
        if len(data) != int(found["size"]) or hashlib.sha256(data).hexdigest() != found["sha256"]:
            raise StoreError("the parts do not join into the archive declared (size or sha256)")
        return data

    def purge_uploads(self) -> int:
        """Clear expired or consumed temporary uploads even when nobody starts another.

        Use the same database clock and ownership check as begin_upload. Lock parents
        first, skipping busy rows, and only then lock their parts. Each batch commits
        independently outside the chain's lock. Keep the separate retry receipts.

        The same batches empty the ledger lines of evaluation jobs that failed under a release
        whose failure left them on the row (`JobStore._fail` empties them now). They are no
        upload and are not counted. A job that can still go on is never touched: retention ends
        an idle one in a step of its own (`end_idle_jobs`), which fails apart from this one.

        Each batch goes on from the last one's ids, so that it does not pass over every live
        upload again, and a read that came back short is not made again while the other goes on.
        Once both have, it looks once more from the start, for what came or was let go
        meanwhile.
        """
        removed = 0
        upload_after: str | None = ""
        job_after: str | None = ""
        while True:
            whole = upload_after == job_after == ""
            reads = []
            if upload_after is not None:
                reads.append(upload_lease.sweep(self.store, STALE_BATCH, upload_after))
            if job_after is not None:
                failed = (
                    "SELECT id FROM store_jobs WHERE state = 'failed' AND lines <> '[]' "
                    "AND id > ? ORDER BY id LIMIT ?"
                )
                reads.append(Read(failed, (job_after, STALE_BATCH), lock=True, skip=True))
            with self.store._db.unchained(reads, after=1) as db:
                uploads = db.found[0] if upload_after is not None else []
                jobs = db.found[-1] if job_after is not None else []
                writes: list[Write] = []
                if uploads:
                    writes.extend(_dropped(uploads, _parts_of(db, uploads)))
                if jobs:
                    emptied = tuple((job["id"], "[]") for job in jobs)
                    writes.append(Update("store_jobs", ("id",), ("lines",), emptied))
                if writes:
                    db.commit_with(writes, "")
            removed += len(uploads)
            upload_after = uploads[-1]["id"] if len(uploads) == STALE_BATCH else None
            job_after = jobs[-1]["id"] if len(jobs) == STALE_BATCH else None
            if upload_after is None and job_after is None:
                if whole:
                    return removed
                upload_after = job_after = ""

    def end_idle_jobs(self) -> int:
        """Fail each evaluation job still running `IDLE_JOB_DAYS` after it was made, with the
        write `JobStore._fail` makes for a failed job: its state, error and end, its ledger
        lines emptied and its claim given back; no event, as no failure chains one. The age
        counts from `created_at`, on the engine's clock that stamped it: nothing records when
        a job last moved, so one whose work was done and whose report was never written is
        lost with the rest.

        The running jobs are read a page at a time by id, each page once, and the expired ones
        of a page locked and ended in one transaction, passing over a row another holds (the
        next sweep finds it). A time that cannot be read (`clock.before`) ends nothing, and
        stops nothing either. Returns how many jobs it failed: retention runs it as a step of its
        own, after the upload sweep, so that either failing leaves the other's outcome and count
        as they were."""
        ended_jobs = 0
        cutoff = clock.utc_now() - timedelta(days=IDLE_JOB_DAYS)
        after = ""
        while True:
            with self.store._db.session(exclusive=False) as db:
                page = db.all(
                    "SELECT id, created_at FROM store_jobs WHERE state = 'running' AND id > ? "
                    "ORDER BY id LIMIT ?",
                    (after, STALE_BATCH),
                )
            expired = [row["id"] for row in page if clock.before(row["created_at"], cutoff)]
            if expired:
                marks = ",".join("?" * len(expired))
                locked = Read(
                    "SELECT id, created_at, claim FROM store_jobs "
                    f"WHERE state = 'running' AND id IN ({marks}) ORDER BY id",
                    tuple(expired),
                    lock=True,
                    skip=True,
                )
                with self.store._db.unchained([locked]) as db:
                    (found,) = db.found
                    ended = _now()
                    rows = tuple(
                        (row["id"], "failed", IDLE_JOB_ERROR, ended, "[]", None, None, row["claim"])
                        for row in found
                        if clock.before(row["created_at"], cutoff)
                    )
                    if rows:
                        changed = (
                            "state",
                            "error",
                            "finished_at",
                            "lines",
                            "claim",
                            "claimed_until",
                        )
                        db.commit_with(
                            [Update("store_jobs", ("id",), changed, rows, compared=("claim",))], ""
                        )
                        ended_jobs += sum(db.counts)
            if len(page) < STALE_BATCH:
                return ended_jobs
            after = str(page[-1]["id"])

    def erase_datasets(self) -> int:
        """Erase each improvement dataset that holds a case whose decision's input was erased or
        purged since: the dataset is a sealed copy of that input. It goes whole, as it is
        refused whole from the moment one source goes (`checked_dataset`): its body is emptied
        and its state is `ERASED`, which no reader serves. How many it erased. Its name, hash,
        counts and check report stay, and so does what an evaluation on it recorded. No event
        says it: none exists for it at this mark.

        Nothing outside the body names its cases, so each dataset still kept is opened, one at
        a time, each once, on a reader; the row is then locked and emptied in a transaction of
        its own under the chain's lock, as a key rotation re-seals it, so that neither writes
        back what the other changed, passing over one another holds (the next sweep finds it). One
        that cannot be read (its key is gone, its body is not what it was) is left as it is and
        stops nothing; the sweep then fails once every other was looked at, since a copy
        it could not judge may remain. An uploaded dataset has no source here, and is never
        touched."""
        erased = unreadable = 0
        after = ""
        while True:
            with self.store._db.session(exclusive=False) as db:
                page = db.all(
                    "SELECT id, org FROM store_datasets WHERE kind = 'improvement' "
                    "AND state <> ? AND id > ? ORDER BY id LIMIT ?",
                    (ERASED, after, STALE_BATCH),
                )
            for row in page:
                try:
                    gone = self._source_gone(str(row["org"]), str(row["id"]))
                except StoreError:
                    unreadable += 1
                    continue
                if not gone:
                    continue
                locked = Read(
                    "SELECT id FROM store_datasets WHERE id = ? AND state <> ?",
                    (row["id"], ERASED),
                    lock=True,
                    skip=True,
                )
                with self.store._db.session(exclusive=True, reads=[locked]) as db:
                    if not db.found[0]:
                        continue
                    emptied = ((row["id"], "", 0, 0, ERASED),)
                    columns = ("data", "sealed", "size", "state")
                    db.commit_with([Update("store_datasets", ("id",), columns, emptied)], "")
                erased += 1
            if len(page) < STALE_BATCH:
                break
            after = str(page[-1]["id"])
        if unreadable:
            raise StoreError(
                f"{unreadable} improvement dataset(s) could not be read, so whether a source of "
                f"theirs was erased is not known ({erased} erased)",
                409,
            )
        return erased

    def _source_gone(self, org: str, dataset_id: str) -> bool:
        """Whether a decision an improvement dataset copied had its input erased or purged."""
        with _dataset_evidence(), self.store._db.snapshot() as db, db.text_as_found():
            row = _improvement.stored(db, org, dataset_id)
            if row is None:
                # Gone meanwhile, or still there and past the bound of a read: not judged.
                if db.one("SELECT 1 AS kept FROM store_datasets WHERE id = ?", (dataset_id,)):
                    raise StoreError(_DATASET_UNAVAILABLE, 409)
                return False
            if row["state"] == ERASED:
                return False  # another sweep erased it meanwhile
            if not isinstance(row["data"], str):
                raise StoreError(_DATASET_UNAVAILABLE, 409)
            text = row["data"]
            if row["sealed"]:
                text = self.store.phi.open("dataset", text, dataset_id)[0]
            raw = text.encode("utf-8")
            if hashlib.sha256(raw).hexdigest() != row["sha256"]:
                raise StoreError(_DATASET_UNAVAILABLE, 409)
            return _improvement.source_gone(
                db, [case["id"] for case in _improvement.cases(raw, "improvement")]
            )

    def finish_upload(self, org: str, upload_id: str) -> None:
        """An upload and its parts removed, once its archive was checked, whatever the check
        found: kept as a version, or refused."""
        org = _org(org)
        upload = "SELECT id FROM store_uploads WHERE id = ? AND org = ?"
        reads = [
            Read(upload, (upload_id, org), lock=True),
            Read(
                f"SELECT upload_id, n FROM store_upload_parts WHERE upload_id IN ({upload})",
                (upload_id, org),
                lock=True,
            ),
            upload_lease.observe(self.store, org, upload_id),
        ]
        # An unchained transaction (ADR-0038, point 5, release N+1): the upload, then its
        # parts, locked in the opening, and removed by key with its COMMIT.
        with self.store._db.unchained(reads) as db:
            found, parts, observed = db.found
            if found:
                upload_lease.available(observed[0])  # a live lease blocks cleanup
                db.commit_with(_dropped(found, parts), "")

    # -- datasets (LP-20g) ------------------------------------------------------------------

    def add_dataset(
        self,
        org: str,
        raw: bytes,
        *,
        by: str,
        name: str,
        digest: str,
        kind: str = "upload",
        selection_limit: int | None = None,
        skipped: int | None = None,
        lease: upload_lease.Lease | None = None,
    ) -> dict[str, Any]:
        """One of `org`'s datasets (JSON Lines), checked exactly as a version is: the PHI
        detector (`PhiRejected`) and the dataset checks against version `digest` (kept and
        shown; a schema or label problem refuses it). Kept sealed under the PHI policy when the
        mode is `encrypt`. It counts against `org`'s quotas as a version does: its `store_datasets`
        quota a day (429), checked first, and its bytes as kept with the files its versions
        hold (`MENDARI_STORE_ORG_BYTES`, 413). Chained `store_dataset.created`, with counts
        only."""
        from mendari.core import phi_detect
        from mendari.evals import dataset_checks
        from mendari.evals.harness import load_dataset

        org, by = _dataset_org(org), _actor(by)
        if not NAME_RE.fullmatch(name):
            raise StoreError("a dataset's name is lower-case letters, digits and hyphens")
        if kind not in ("upload", "improvement"):
            raise ValueError("a dataset is an upload or an improvement dataset")
        if kind == "upload" and len(raw) > _dataset_bytes():
            raise StoreError("the dataset exceeds the write limit", 413)
        if lease is not None and (
            lease.org != org
            or kind != "upload"
            or len(raw) != lease.size
            or hashlib.sha256(raw).hexdigest() != lease.digest
        ):
            raise StoreError("the upload does not match this dataset", 409)
        self.refuse_over_dataset_quota(org, len(raw))  # before the detector, load and checks
        # An improvement dataset (LP-20i) is the organization's own reviewed decisions: patients'
        # inputs by construction, so the PHI detector is not for it; it is always sealed where
        # the policy seals.
        if kind == "upload":
            found = phi_detect.detect_files({f"{name}.jsonl": raw})
            if phi_detect.rejects(found):
                raise PhiRejected(found.to_json())
        elif self.store.phi.mode == "hash":
            raise StoreError(
                "PHI mode hash keeps no patient text: switch to encrypt mode to store "
                "improvement datasets",
                409,
            )
        if self.store.phi.mode == "off":
            self.store.refuse_plaintext()
        if kind == "improvement" and len(raw) > _dataset_bytes():
            raise StoreError("the improvement dataset is too large", 413)
        with _dataset_evidence():
            if kind == "improvement":
                # Check explicit ids and ambiguous members before the general loader can
                # normalize them or assign defaults. Stop at the route's case limit.
                _improvement.check_document(raw, kind)
            row = self.version(org, digest)
            if row["state"] == WITHDRAWN:
                raise StoreError(f"version {digest} is {row['state']}", 409)
            agent = self.load(org, digest)
        try:
            data = load_dataset(f"{name}.jsonl", name=name, raw=raw, label=f"{name}.jsonl")
        except Unavailable:
            raise
        except MendariError as error:
            if kind == "improvement":
                raise StoreError(_DATASET_UNAVAILABLE, 409) from None
            raise StoreError(str(error)) from None
        if kind == "upload":
            with _dataset_evidence():
                _improvement.check_document(raw, kind)
        report = dataset_checks.check(agent, data, training={})
        if not report.passed:
            raise StoreError("the dataset does not fit the agent: schema or label problems", 422)
        claim = idempotency.claimed(
            store_admin.IMPROVEMENT if kind == "improvement" else store_admin.DATASET
        )
        if claim is not None and (claim.scope.org != org or claim.scope.principal != by):
            raise StoreError("the original dataset owner changed", 409)
        dataset_id, now = claim.ids[0] if claim is not None else str(uuid.uuid4()), _now()
        state = "ready"
        text = raw.decode("utf-8")
        kept = (
            self.store.phi.seal("dataset", text, dataset_id)
            if self.store.phi.mode == "encrypt"
            else text
        )
        size = len(kept.encode("utf-8"))
        if size > _dataset_bytes():
            raise StoreError("the sealed dataset exceeds the write limit", 413)
        # The byte quota with the size as kept, on a reader before the lock: its read scans the
        # organization's versions and every file (section 2.6), exact up to the organization's
        # own uploads and datasets in flight at once (docs/operations/agent-store.md).
        with self.store._db.session(exclusive=False) as db:
            self._refuse_over_bytes(db, org, size, self._org_shas(db, org))
        head = None
        if kind == "improvement":
            with _dataset_evidence(), self.store._db.snapshot() as db, db.text_as_found():
                if claim is not None:
                    if selection_limit is None or skipped is None or len(claim.ids) != 3:
                        raise StoreError("missing improvement selection", 409)
                    _, selection = _improvement.selection(db, org, digest, selection_limit)
                    if selection != claim.ids[1]:
                        raise StoreError("the selected reviews changed before publication", 409)
                head = _improvement.sources(
                    db,
                    self.store.phi,
                    org,
                    digest,
                    agent.id,
                    data.records,
                    sealed=self.store.phi.mode == "encrypt",
                )
        quota = _quota_read(org, "store_datasets")
        reads = [*self.store._note_reads(), *([] if quota is None else [quota])]
        if lease is not None:
            reads.append(lease.read())
        # What the store may keep (a protected database under `off`, a retired key under
        # `encrypt`) and the day's dataset quota, keyed, in the opening; the dataset, the day's
        # usage and its event in one write sent with its COMMIT (ADR-0038).
        with self.store._db.session(exclusive=True, reads=reads) as db:
            if lease is not None:
                lease.check(db.found[-1])
            self.store._sealing_refused(db.found[:2])
            if quota is not None:
                _refused_quota(db.found[2], "store_datasets")
            self.check_dataset_head(db, head)
            payload = {"dataset": dataset_id, "sha256": data.sha256, "kind": kind,
                       "cases": len(data.records), "by": by}  # fmt: skip
            chained = self.store._bound(payload, org)
            (event,) = self.store._append_many(
                db, "store_dataset.created", [(f"store_dataset:{dataset_id}", chained)]
            )
            columns = (
                "id",
                "org",
                "name",
                "agent_id",
                "digest",
                "sha256",
                "cases",
                "data",
                "sealed",
                "report",
                "created_by",
                "created_at",
                "state",
                "kind",
                "size",
            )
            values = (dataset_id, org, name, agent.id, digest, data.sha256, len(data.records),
                      kept, int(self.store.phi.mode == "encrypt"), _canonical(report.data), by,
                      now, state, kind, size)  # fmt: skip
            answer = _dataset_shown(dict(zip(columns, values, strict=True)))

            def size_check(writes: Sequence[Write]) -> None:
                if db.planned_bytes(writes) > _dataset_bytes():
                    raise StoreError("the dataset and its receipt exceed the write limit", 413)

            store_admin.commit_dataset(
                db,
                claim,
                event,
                [
                    Insert("store_datasets", columns, (values,)),
                    Insert(
                        "store_usage",
                        ("org", "day", "uploads", "bytes", "datasets"),
                        ((org, clock.today().isoformat(), 0, size, 1),),
                        "ON CONFLICT (org, day) DO UPDATE SET "
                        "datasets = COALESCE(store_usage.datasets, 0) + 1, "
                        "bytes = store_usage.bytes + excluded.bytes",
                    ),
                ],
                answer,
                skipped=skipped,
                lease=lease,
                check=size_check,
            )
        return answer

    def _dataset_row(self, org: str, dataset_id: str, *, kind_only: bool = False) -> Any:
        org = _dataset_org(org)
        columns = "kind" if kind_only else _DATASET_METADATA
        with self.store._db.session(exclusive=False) as db:
            found = db.one(
                f"SELECT {columns} FROM store_datasets WHERE id = ? AND org = ?",
                (dataset_id, org),
            )
        if found is None:
            raise StoreError("no such dataset in this organization's store", 404)
        return found

    def dataset_kind(self, org: str, dataset_id: str) -> str:
        """Choose the required permission without loading a possibly damaged check report.
        A consumer must still verify the dataset and all its evidence before use."""
        return str(self._dataset_row(org, dataset_id, kind_only=True)["kind"])

    def dataset(self, org: str, dataset_id: str) -> dict[str, Any]:
        """One of `org`'s datasets as its uploader may see it: its name, SHA-256, how many cases,
        the version it was checked against and its check report (ids and counts). Never a
        case."""
        return _dataset_shown(self._dataset_row(org, dataset_id))

    def datasets(self, org: str) -> list[dict[str, Any]]:
        org = _dataset_org(org)
        with self.store._db.session(exclusive=False) as db:
            rows = db.all(
                f"SELECT {_DATASET_METADATA} FROM store_datasets WHERE org = ? "
                "ORDER BY created_at DESC, id",
                (org,),
            )
        return [_dataset_shown(row) for row in rows]

    def improvement_selection(self, org: str, digest: str, limit: int) -> tuple[list[str], str]:
        org = _dataset_org(org)
        with _dataset_evidence(), self.store._db.snapshot() as db, db.text_as_found():
            return _improvement.selection(db, org, digest, limit)

    def improvement_agent_ids(self, org: str, digest: str) -> list[str]:
        """The agent and any copied-from agent whose reviewed decisions may supply cases."""
        org = _dataset_org(org)
        with _dataset_evidence(), self.store._db.snapshot() as db, db.text_as_found():
            return _improvement.agent_ids(db, org, digest)

    @staticmethod
    def check_dataset_head(db: Session, head: str | None) -> None:
        """Before appending in a converted exclusive session, fence a stale improvement read.
        Every source erase, purge and rotation appends under this same lock. A different head,
        even an unrelated append, requires fresh validation outside it. No extra SQL here."""
        if head is not None and (
            not db.exclusive or db.head_rows.get("audit_events", {}).get("hash") != head
        ):
            raise DatasetMoved(_DATASET_UNAVAILABLE, 409)

    def refresh_dataset(self, org: str, dataset_id: str, checked: CheckedDataset) -> CheckedDataset:
        """Check before using another case. On a changed chain, validate every source again.

        Deletions, purges and key retirement are chained. The read is a
        point-in-time decision. A publication must still compare the head in
        its own transaction. Never substitute a newer dataset mid-run.
        """
        org = _dataset_org(org)
        if (org, dataset_id) != (checked.org, checked.dataset_id):
            raise StoreError(_DATASET_UNAVAILABLE, 409)
        if checked.head is None:
            return checked
        with self.store._db.session(exclusive=False) as db:
            seen = db.one("SELECT hash FROM audit_events ORDER BY seq DESC LIMIT 1")
        if seen and seen["hash"] == checked.head:
            return checked
        fresh = self.checked_dataset(org, dataset_id)
        if fresh.head is None or fresh.raw != checked.raw or fresh.name != checked.name:
            raise StoreError(_DATASET_UNAVAILABLE, 409)
        return fresh

    def checked_dataset(self, org: str, dataset_id: str) -> CheckedDataset:
        """Check a whole dataset and its sources at one cut. Never serve a partial version."""
        org = _dataset_org(org)
        with _dataset_evidence(), self.store._db.snapshot() as db, db.text_as_found():
            row = _improvement.stored(db, org, dataset_id)
            if row is None:
                raise StoreError("no such dataset in this organization's store", 404)
            if (
                row["state"] != "ready"
                or row["sealed"] not in (0, 1)
                or not isinstance(row["data"], str)
                or not NAME_RE.fullmatch(row["name"])
            ):
                raise StoreError(_DATASET_UNAVAILABLE, 409)
            kind = row["kind"]
            if kind == "improvement" and self.store.phi.mode == "hash":
                raise StoreError(_DATASET_UNAVAILABLE, 409)
            text = row["data"]
            if row["sealed"]:
                text = self.store.phi.open("dataset", text, dataset_id)[0]
            if not isinstance(text, str):
                raise StoreError(_DATASET_UNAVAILABLE, 409)
            raw = text.encode("utf-8")
            created = _improvement.committed(db, row, raw)
            records = list(_improvement.cases(raw, kind))
            if len(records) != row["cases"]:
                raise StoreError(_DATASET_UNAVAILABLE, 409)
            head = None
            if kind == "improvement":
                head = _improvement.sources(
                    db,
                    self.store.phi,
                    org,
                    row["digest"],
                    row["agent_id"],
                    records,
                    sealed=bool(row["sealed"]),
                    before=created,
                )
            return CheckedDataset(raw, row["name"], kind, records, head, org, dataset_id, created)

    def dataset_bytes(self, org: str, dataset_id: str) -> tuple[bytes, str]:
        """A ready dataset's original JSON Lines and name, for a job, never a route."""
        checked = self.checked_dataset(org, dataset_id)
        return checked.raw, checked.name

    # -- promotion (LP-20h) ---------------------------------------------------------------------

    def authors(self, org: str, digest: str) -> list[str]:
        """Everyone who made a version on the chain from `digest` back to its upload or copy:
        none of them may promote it (an edit by a second person frees nobody)."""
        found: list[str] = []
        seen: set[str] = set()
        current: str | None = digest
        with self.store._db.session(exclusive=False) as db:
            while current is not None and current not in seen:
                seen.add(current)
                row = db.one(
                    "SELECT created_by, parent_digest FROM store_versions WHERE org = ? "
                    "AND digest = ?",
                    (org, current),
                )
                if row is None:
                    break
                if row["created_by"] not in found:
                    found.append(str(row["created_by"]))
                current = row["parent_digest"]
        return found

    def promote(
        self,
        org: str,
        digest: str,
        *,
        approver: str,
        reports: list[str],
        reference: str,
        note: str | None = None,
        automate: bool = False,
        served_ids: Iterable[str] = (),
    ) -> dict[str, Any]:
        """Sign a version off to be served to `org` (LP-20h), chained `store_version.promoted`
        with the digest, its authors, the approver and the reports relied on; the promoted
        version of the same agent before it is retired in the same transaction. Refused when
        the approver made any version on its chain, no report is named or a named report is not
        `org`'s evaluation of exactly this digest, the version is not a validated draft
        (withdrawn or with validation problems), the deployment serves its id from disk, or an
        agent of risk level 4 or above is promoted to automate (it never does, ADR-0002)."""
        org, approver = _org(org), _actor(approver)
        reference = " ".join(reference.split())
        if not reference or len(reference) > MAX_REASON_CHARS:
            raise StoreError(f"a reference is one line of 1 to {MAX_REASON_CHARS} characters")
        if note is not None and len(note) > 2000:
            raise StoreError("a note is 2,000 characters at most")
        if not reports:
            raise StoreError("a promotion names the evaluation reports it relied on")
        row = self.version(org, digest)
        authors = self.authors(org, digest)
        if approver in authors:
            raise StoreError(
                "the author of a version, or of any version it was made from, cannot promote "
                "it: someone else signs it off",
                403,
            )
        if row["state"] not in (DRAFT, RETIRED):
            raise StoreError(f"version {digest} is {row['state']}", 409)
        if row["validation"]:
            raise StoreError("a version that does not validate is not promoted", 409)
        if row["agent_id"] in set(served_ids):
            raise StoreError(
                f"this deployment serves {row['agent_id']} from disk: a store version never "
                "replaces it",
                409,
            )
        agent = self.load(org, digest)
        if automate and int(agent.manifest.risk.level) >= 4:
            raise StoreError("an agent of risk level 4 or above never automates (ADR-0002)")
        claim = self.store.keyed("store_version.promoted")
        named = sorted(set(reports))
        marks = ", ".join("?" for _ in named)
        version = Read(
            "SELECT state AS version_state FROM store_versions WHERE id = ?", (row["id"],)
        )
        reads = [
            Read(
                f"SELECT id, report FROM eval_reports WHERE org = ? AND id IN ({marks})",
                (org, *named),
            ),
            Read(
                "SELECT id, version_id, digest FROM store_promotions WHERE org = ? "
                "AND agent_id = ? AND retired_at IS NULL",
                (org, row["agent_id"]),
            ),
            self.store.key_lookup(claim, version),
        ]
        # The reports it names, its state now and the promotion in force for its agent, keyed,
        # in the opening; the promotion, the one it replaces, both versions' states and the
        # events in one write sent with its COMMIT (ADR-0038).
        with self.store._db.session(exclusive=True, reads=reads) as db:
            evaluated, held, states = db.found
            if claim is not None:
                claim.check_opening(states[0])
            of = {str(found["id"]): json.loads(found["report"]) for found in evaluated}
            for at, report_id in enumerate(reports):
                agent_named = of[report_id].get("agent", {}) if report_id in of else None
                if agent_named is None or agent_named.get("digest") != digest:
                    raise StoreError(
                        f"reports[{at}] is not this organization's evaluation of this version",
                        422,
                    )
            if not states or states[0]["version_state"] not in (DRAFT, RETIRED):
                raise StoreError(f"version {digest} is no longer a draft", 409)
            now, promotion_id = _now(), str(uuid.uuid4())
            before = held[0] if held else None
            writes: list[Write] = []
            moved: tuple[tuple[Any, ...], ...] = ()
            retirement = None
            if before is not None:
                writes.append(
                    Update(
                        "store_promotions",
                        ("id",),
                        ("retired_at", "retired_by"),
                        ((before["id"], now, approver),),
                    )
                )
                moved = ((before["version_id"], RETIRED, now),)
                payload = {"digest": before["digest"], "by": approver, "promotion": before["id"],
                           "replaced_by": promotion_id}  # fmt: skip
                chained = self.store._bound(payload, org)
                (retirement,) = self.store._append_many(
                    db,
                    "store_version.retired",
                    [(f"store_version:{before['version_id']}", chained)],
                )
            columns = (
                "id",
                "org",
                "agent_id",
                "digest",
                "version",
                "version_id",
                "authors",
                "approver",
                "reports",
                "reference",
                "note",
                "automate",
                "created_at",
            )
            values = (promotion_id, org, row["agent_id"], digest, row["version"], row["id"],
                      _canonical(authors), approver, _canonical(named), reference, note,
                      int(automate), now)  # fmt: skip
            writes.append(Insert("store_promotions", columns, (values,)))
            writes.append(_states((*moved, (row["id"], PROMOTED, now))))
            payload = {
                "digest": digest,
                "promotion": promotion_id,
                "authors": authors,
                "approver": approver,
                "reports": named,
                "automate": automate,
            }
            chained = self.store._bound(payload, org)
            (event,) = self.store._append_many(
                db, "store_version.promoted", [(f"store_version:{row['id']}", chained)]
            )
            # A read after COMMIT could already see another approver's retirement.
            created = dict(zip(columns, values, strict=True))
            answer = store_admin.promotion_shown(
                {**created, "retired_at": None, "retired_by": None}
            )
            store_admin.commit(self.store, db, claim, event, writes, answer, retirement=retirement)
        if before is not None:
            self._forget(str(before["digest"]))
        return answer

    def retire(self, org: str, promotion_id: str, *, by: str) -> dict[str, Any]:
        """Withdraw a promotion: its version is `retired`, and the organization serves no version
        of that agent until another is promoted. Chained `store_version.retired`."""
        org, by = _org(org), _actor(by)
        claim = self.store.keyed("store_version.retired")
        promotion = Read(
            "SELECT id, version_id, digest, retired_at, agent_id, version, authors, approver, "
            "reports, reference, note, automate, created_at AS promoted_at "
            "FROM store_promotions WHERE id = ? AND org = ?",
            (promotion_id, org),
        )
        reads = [self.store.key_lookup(claim, promotion)]
        with self.store._db.session(exclusive=True, reads=reads) as db:
            (rows,) = db.found
            if claim is not None:
                claim.check_opening(rows[0])
            if not rows or rows[0]["id"] is None:
                raise StoreError("no such promotion in this organization", 404)
            found = rows[0]
            if found["retired_at"] is not None:
                raise StoreError("this promotion is retired already", 409)
            now = _now()
            payload = {"digest": found["digest"], "by": by, "promotion": promotion_id}
            chained = self.store._bound(payload, org)
            (event,) = self.store._append_many(
                db, "store_version.retired", [(f"store_version:{found['version_id']}", chained)]
            )
            retired = Update(
                "store_promotions",
                ("id",),
                ("retired_at", "retired_by"),
                ((promotion_id, now, by),),
            )
            moved = _states(((found["version_id"], RETIRED, now),))
            answer = store_admin.promotion_shown(
                {**found, "created_at": found["promoted_at"], "retired_at": now, "retired_by": by}
            )
            store_admin.commit(self.store, db, claim, event, [retired, moved], answer)
        self._forget(str(found["digest"]))
        return answer

    def promotion(self, org: str, promotion_id: str) -> dict[str, Any]:
        with self.store._db.session(exclusive=False) as db:
            found = db.one(
                "SELECT * FROM store_promotions WHERE id = ? AND org = ?", (promotion_id, org)
            )
        if found is None:
            raise StoreError("no such promotion in this organization", 404)
        return store_admin.promotion_shown(found)

    def promotions(self, org: str) -> list[dict[str, Any]]:
        """`org`'s promotions, newest first, the ones in force and the retired."""
        org = _org(org)
        with self.store._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT * FROM store_promotions WHERE org = ? ORDER BY created_at DESC, id", (org,)
            )
        return [store_admin.promotion_shown(row) for row in rows]

    def promoted(self, org: str) -> dict[str, tuple[str, str, bool]]:
        """What `org` is served from its store: agent id -> (digest, promotion id, whether it was
        promoted to automate), the promotions in force. One indexed read."""
        with self.store._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT agent_id, digest, id, automate FROM store_promotions WHERE org = ? "
                "AND retired_at IS NULL",
                (org,),
            )
        return {
            str(r["agent_id"]): (str(r["digest"]), str(r["id"]), bool(int(r["automate"])))
            for r in rows
        }

    # -- proposed tests from the improvement dataset (LP-20i) -------------------------------------

    def dataset_records(self, org: str, dataset_id: str) -> list[dict[str, Any]]:
        """A ready dataset's records, opened: for a job or a proposed test, never a route."""
        return self.checked_dataset(org, dataset_id).records

    def proposals(self, org: str, digest: str) -> dict[tuple[str, str], str]:
        """What `org`'s authors decided of the proposed tests for version `digest`: (dataset,
        case) -> `accepted` or `dismissed`."""
        with self.store._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT dataset_id, case_id, state FROM store_proposals WHERE org = ? "
                "AND digest = ?",
                (_org(org), digest),
            )
        return {(str(r["dataset_id"]), str(r["case_id"])): str(r["state"]) for r in rows}

    def decide_proposal(
        self, org: str, digest: str, dataset_id: str, case_id: str, *, by: str, accept: bool
    ) -> dict[str, Any]:
        """Accept or dismiss one proposed test (a case of an improvement dataset) for a version:
        accepted ones run with its own tests and are shown apart. They stay beside it in the
        store, never in its files, so its digest never changes. Chained, naming the dataset,
        the case and the digest, never an input."""
        org, by = _org(org), _actor(by)
        self.version(org, digest)
        checked = self.checked_dataset(org, dataset_id)
        if checked.kind != "improvement":
            raise StoreError("proposed tests come from an improvement dataset", 422)
        if case_id not in {r["id"] for r in checked.records}:
            raise StoreError("no such case in that dataset", 404)
        state, now = ("accepted" if accept else "dismissed"), _now()
        answer = {"dataset": dataset_id, "case": case_id, "digest": digest, "state": state}
        claim = self.store.keyed(store_admin.PROPOSAL)
        # Check an earlier choice before a changed source head can hide a concurrent commit.
        with self.store._db.session(exclusive=True, reads=self.store.key_reads(claim)) as db:
            if claim is not None:
                claim.check_opening(db.found[-1][0])
            self.check_dataset_head(db, checked.head)
            decided = Insert(
                "store_proposals",
                ("id", "org", "digest", "dataset_id", "case_id", "state", "decided_by",
                 "decided_at"),
                ((str(uuid.uuid4()), org, digest, dataset_id, case_id, state, by, now),),
                "ON CONFLICT (org, digest, dataset_id, case_id) DO UPDATE SET "
                "state = excluded.state, decided_by = excluded.decided_by, "
                "decided_at = excluded.decided_at",
            )  # fmt: skip
            payload = {"dataset": dataset_id, "case": case_id, "digest": digest, "by": by}
            entries = [(f"store_dataset:{dataset_id}", self.store._bound(payload, org))]
            if accept:
                (event,) = self.store._append_many(db, "store_dataset.proposal_accepted", entries)
            else:
                (event,) = self.store._append_many(db, "store_dataset.proposal_dismissed", entries)
            store_admin.commit(self.store, db, claim, event, [decided], answer)
        return answer

    # -- the operator's check -------------------------------------------------------------------

    def verify(self) -> dict[str, Any]:
        """Every kept file hashes to its key and has its size, and every version whose files are
        kept hashes to its digest (`mendari store verify`). Read only.

        Beside that integrity, `nul_bytes` lists (ADR-0034) each version whose files are kept
        and one of whose files the digest covers holds a NUL byte (`versions`: organization,
        agent, version, digest and the first such file, in the digest's order), and each
        approval in force under one of their digests, in any organization (`approvals`: a
        governance approval neither revoked nor expired, a registry approval not revoked; an
        approval names no bytes, so the operator looks at each). Such a version no longer loads,
        and still hashes to its digest in framing 1 (`framing_1`, read past the refusal), so it
        is never a problem here: `ok` is about integrity alone."""
        problems: list[str] = []
        kept: dict[str, bytes] = {}
        sizes: dict[str, int] = {}
        # A named long read (ADR-0029): every file's bytes.
        with self.store._db.session(exclusive=False, long=True) as db:
            # Each file's content and size in one read: a purge meanwhile removes both or neither.
            for row in db.all("SELECT sha256, size, data FROM store_files"):
                kept[str(row["sha256"])] = bytes(row["data"])
                sizes[str(row["sha256"])] = int(row["size"])
            versions = db.all(
                "SELECT id, org, agent_id, version, digest, files FROM store_versions"
            )
            in_force = [
                {"kind": "governance", **row}
                for row in db.all(
                    "SELECT id, org, agent_id, agent_digest FROM governance_approvals "
                    "WHERE revoked_at IS NULL AND expires_at > ?",
                    (_now(),),
                )
            ] + [
                {"kind": "registry", **row}
                for row in db.all(
                    "SELECT id, org, agent_id, agent_digest FROM registry_approvals "
                    "WHERE revoked_at IS NULL"
                )
            ]
        for sha, data in kept.items():
            if hashlib.sha256(data).hexdigest() != sha or len(data) != sizes[sha]:
                problems.append(f"file {sha}: its content does not hash to its key")
        checked = unkept = 0
        held: list[dict[str, str]] = []
        for row in versions:
            listed = json.loads(row["files"])
            if not all(item["sha256"] in kept for item in listed):
                unkept += 1
                continue
            files = {item["path"]: kept[item["sha256"]] for item in listed}
            with tempfile.TemporaryDirectory(prefix="mendari-store-") as scratch:
                root = Path(scratch) / "agent"
                _write(files, root)
                # Framing 1 past the refusal: a version that holds a NUL byte still hashes to
                # its digest, and is listed rather than called corrupt.
                framed = framing_1(root)
            if framed.digest != row["digest"]:
                problems.append(f"version {row['id']}: its files do not hash to its digest")
            if framed.held is not None:
                held.append(
                    {
                        "org": str(row["org"]),
                        "agent_id": str(row["agent_id"]),
                        "version": str(row["version"]),
                        "digest": str(row["digest"]),
                        "path": framed.held,
                    }
                )
            checked += 1
        digests = {version["digest"] for version in held}
        approvals = [
            {
                "kind": approval["kind"],
                "id": str(approval["id"]),
                "org": str(approval["org"]),
                "agent_id": str(approval["agent_id"]),
                "digest": str(approval["agent_digest"]),
            }
            for approval in in_force
            if approval["agent_digest"] in digests
        ]
        return {
            "ok": not problems,
            "files": len(kept),
            "versions": checked,
            "freed": unkept,
            "problems": problems,
            "nul_bytes": {
                "versions": sorted(
                    held, key=lambda v: (v["org"], v["agent_id"], v["version"], v["digest"])
                ),
                "approvals": sorted(approvals, key=lambda a: (a["kind"], a["id"])),
            },
        }


LOG_PIN = "registry.log-pin."


def _pin_prefix(org: str) -> str:
    return LOG_PIN + hashlib.sha256(org.encode()).hexdigest() + "."


def _pin_name(org: str, registry: str) -> str:
    return _pin_prefix(org) + hashlib.sha256(registry.encode()).hexdigest()


def _pin_hash(data: object) -> str:
    if not isinstance(data, str):
        raise HubError("this organization's registry log pin cannot be read")
    return hashlib.sha256(data.encode()).hexdigest()


@dataclass
class _OrgWithdrawals:
    """One statement, two indexed keys for this version's organization and registry.
    Keep just the last pin's hash and verdict. Consecutive writes can have the
    same timestamp, so only identical contents can reuse the signature check."""

    store: AuditStore
    org: str
    _last: tuple[tuple[str, str, str], bool] | None = None

    def __call__(self, registry: str, subject: str) -> bool:
        from mendari.hub.pull_log import PIN, unique_members, withdrawn

        with self.store._db.session(exclusive=False) as db:
            row = db.one(
                "SELECT (SELECT value FROM store_pins WHERE org = ? AND registry = ? "
                "AND name = ?) AS pin, (SELECT value FROM settings WHERE name = ?) AS expected",
                (self.org, registry, PIN, _pin_name(self.org, registry)),
            )
        data, expected = row["pin"], row["expected"]
        if data is None and expected is None:
            return False  # a legacy registry with no log
        try:
            digest = _pin_hash(data)
            if digest != expected:
                raise ValueError
            key = registry, subject, digest
            last = self._last
            if last is not None and last[0] == key:
                return last[1]
            pin = json.loads(data, object_pairs_hook=unique_members)
            if not isinstance(pin, dict):
                raise ValueError
        except (ValueError, RecursionError):
            raise HubError("this organization's registry log pin cannot be read") from None
        result = withdrawn(pin, subject, None)
        self._last = key, result
        return result


class OrgPins:
    """The registry keys one organization pinned (`hub/client.py` `Pins`), in the engine's
    database (`store_pins`): a namespace's key ids, each registry's own key id and the
    state of its log. These pins outlive a server instance. From first use they are
    what a changed key is refused against. Per organization: one organization accepting a
    publisher's new key changes nothing for another. Outside the chain, as the command line's
    pins are in a file; the version each was pinned for names its key in its own event.

    A logged registry also has a separate setting for this organization. It binds every
    version from that registry to the latest pin, including its original root, head and
    withdrawals. It commits with the pin. Losing or reverting a pin alone cannot turn a
    logged version into an unlogged one, even on restart. A rollback of the whole database
    requires independent recovery evidence."""

    where = "this organization's pinned keys (the deployment's database, table store_pins)"

    def __init__(
        self, store: AuditStore, org: str, by: str, *, pull: PullReservation | None = None
    ) -> None:
        self.store, self.org, self.by = store, _org(org), _actor(by)
        self._pull = pull
        # What the last `read` found, by registry and name: what a `write` after it changes, and
        # refuses to change where another writer changed it since (None: nothing read yet).
        self._seen: dict[tuple[str, str], Any] | None = None

    def read(self) -> dict[str, Any]:
        with self.store._db.snapshot() as db:
            rows = db.all("SELECT registry, name, value FROM store_pins WHERE org = ?", (self.org,))
            bindings = self._bindings()
            hashes = db.all(bindings.sql, bindings.params)
        self._seen = _pins_found(self.org, rows, hashes)
        pins: dict[str, Any] = {}
        for (registry, name), value in self._seen.items():
            pins.setdefault(registry, {})[name] = value
        return pins

    def _bindings(self) -> Read:
        return Read(
            "SELECT name, value FROM settings WHERE name LIKE ?", (_pin_prefix(self.org) + "%",)
        )

    def write(self, pins: Mapping[str, Any]) -> None:
        """Keep `pins` (`Pins.write`: every registry's, whole), writing what changed since the
        last `read`, as a compare-and-set: the caller made its change from what it read, so a
        pin another writer changed since (another pull for this organization at once, accepting
        another key or pinning on first use) refuses the write whole (`StoreBusy("row")`,
        nothing written: the pull is sent again and checks against the pins as they now are),
        never merged into a list or overwritten. One unchained transaction (ADR-0038, point
        5, release N+1), alone with the organization's pins (`alone`: a pin not yet written has
        no row to lock) and their rows locked, its write sent with its COMMIT. A write with no
        read before it changes the pins as they are."""
        wanted = {
            (str(registry), str(name)): value
            for registry, names in pins.items()
            for name, value in dict(names).items()
        }
        if self._seen is None:
            self.read()
        base = self._seen
        assert base is not None  # `read` sets it
        expected = {key: base.get(key) for key in wanted}
        if not self._compare(expected, wanted):
            raise StoreBusy(
                "row", "this organization's pinned keys changed while they were checked"
            )
        self._seen = {**base, **wanted}

    def compare_and_set(
        self, registry: str, expected: Mapping[str, Any], changes: Mapping[str, Any]
    ) -> bool:
        """Compare specific pins, even a missing pin (None) and even for a read-only step.
        A registry pull may make several other reads while fetching a proof. Its comparison
        must use the snapshot that went into that proof, never the last read on this object."""
        from mendari.hub.pull_log import PIN

        assert changes.keys() <= expected.keys()
        matched = self._compare(
            {(registry, name): value for name, value in expected.items()},
            {(registry, name): value for name, value in changes.items()},
        )
        if not matched and self._pull is not None and changes and PIN not in changes:
            # A first-use or rotation race needs a fresh check against the
            # winner. Log races follow PullLog's own proof recovery instead.
            raise StoreBusy("row", "the organization's pinned keys changed during verification")
        return matched

    def _compare(
        self,
        expected: Mapping[tuple[str, str], Any],
        wanted: Mapping[tuple[str, str], Any],
    ) -> bool:
        from mendari.hub.pull_log import PIN

        held_rows = Read(
            "SELECT registry, name, value FROM store_pins WHERE org = ?", (self.org,), lock=True
        )
        reads = [held_rows, self._bindings()]
        if self._pull is not None and wanted:
            reads.append(self._pull.author())
        now = _now()
        with (
            repeatable(),
            self.store._db.unchained(reads, alone=f"store_pins:{self.org}") as db,
        ):
            rows, bindings = db.found[:2]
            stored = _pins_found(self.org, rows, bindings)
            if any(stored.get(key) != value for key, value in expected.items()):
                return False
            if self._pull is not None and not wanted:
                # PullLog.recheck just compared the verified snapshot. Retain
                # its checked companion hash without serializing the log again.
                for registry, name in expected:
                    if name == PIN:
                        key = _pin_name(self.org, registry)
                        digest = next((r["value"] for r in bindings if r["name"] == key), None)
                        self._pull.log = (key, digest)
            changed = {
                key: _canonical(value) for key, value in wanted.items() if stored.get(key) != value
            }
            if changed:
                writes: list[Write] = [
                    Insert(
                        "store_pins",
                        ("org", "registry", "name", "value", "pinned_by", "pinned_at"),
                        tuple(
                            (self.org, *key, data, self.by, now) for key, data in changed.items()
                        ),
                        "ON CONFLICT (org, registry, name) DO UPDATE SET "
                        "value = excluded.value, pinned_by = excluded.pinned_by, "
                        "pinned_at = excluded.pinned_at",
                    )
                ]
                logged = tuple(
                    (_pin_name(self.org, registry), _pin_hash(data))
                    for (registry, name), data in changed.items()
                    if name == PIN
                )
                if logged:
                    writes.append(
                        Insert(
                            "settings",
                            ("name", "value"),
                            logged,
                            "ON CONFLICT (name) DO UPDATE SET value = excluded.value",
                        )
                    )
                if self._pull is None:
                    db.commit_with(writes, "")
                else:
                    self._pull.pin(db, writes)
        return True


def _pins_found(
    org: str, rows: Iterable[Mapping[str, Any]], bindings: Iterable[Mapping[str, Any]]
) -> dict[tuple[str, str], Any]:
    """An organization's pins as `store_pins` holds them, by registry and name."""
    from mendari.hub.pull_log import PIN, unique_members

    try:
        pins = {}
        found = {}
        for row in rows:
            registry, name = str(row["registry"]), str(row["name"])
            if name == PIN:
                found[_pin_name(org, registry)] = _pin_hash(row["value"])
            pins[registry, name] = json.loads(row["value"], object_pairs_hook=unique_members)
        if found != {row["name"]: row["value"] for row in bindings}:
            raise ValueError
        return pins
    except (ValueError, TypeError, RecursionError):
        raise HubError("this organization's pinned keys cannot be read") from None


class _FilesGone(Exception):
    """A version's session found files it keeps by SHA-256 missing (a purge took them after
    they were kept, before its lock): rolled back, and those files kept again, each once
    (`_insert`)."""

    def __init__(self, shas: set[str]) -> None:
        super().__init__(f"{len(shas)} file(s) gone")
        self.shas = shas


def _states(rows: tuple[tuple[Any, ...], ...]) -> Update:
    """Versions' states moved (`rows`: each its id, its new state and when), by their keys: the
    rows the session's opening read, under the chain's lock, which every write of a version's
    state holds."""
    return Update("store_versions", ("id",), ("state", "state_at"), rows)


def _present_read(files: Iterable[str]) -> Read:
    """Which of `files` (SHA-256s, at least one) `store_files` holds: a read by their keys."""
    shas = tuple(files)
    marks = ", ".join("?" for _ in shas)
    return Read(f"SELECT sha256 FROM store_files WHERE sha256 IN ({marks})", shas)


def _present(db: Session, files: Mapping[str, bytes]) -> set[str]:
    """Which of `files` (by SHA-256) `store_files` holds, read by their keys in `db`."""
    if not files:
        return set()
    read = _present_read(files)
    return {str(row["sha256"]) for row in db.all(read.sql, read.params)}


def _existing_reads(org: str, digest: str, parent: str | None) -> list[Read]:
    """What `_refused_existing` decides on, each keyed: whether `org` holds `digest`, and the
    state of `parent`, if one is named."""
    reads = [Read("SELECT id FROM store_versions WHERE org = ? AND digest = ?", (org, digest))]
    if parent is not None:
        reads.append(
            Read("SELECT state FROM store_versions WHERE org = ? AND digest = ?", (org, parent))
        )
    return reads


def _refused_existing(found: list[list[dict[str, Any]]], digest: str, parent: str | None) -> None:
    """A `StoreError` when `org` holds `digest` already (409), or `parent` is not a version of
    `org`'s that one may build on, from `_existing_reads`' rows (`found`, first)."""
    if found[0]:
        raise StoreError(
            f"this organization's store holds {digest} already: a version never changes", 409
        )
    if parent is not None:
        if not found[1]:
            raise StoreError("no such version in this organization's store", 404)
        state = found[1][0]["state"]
        if state == WITHDRAWN:
            raise StoreError(f"version {parent} is {state}: nothing builds on it")


def _quota_read(org: str, metric: str) -> Read | None:
    """What `org` has added today of a daily store quota (`metric`, `_DAILY`), keyed by the
    organization and the day; None when the quota is unset (`MENDARI_ORG_DAILY_LIMITS`)."""
    from mendari import settings

    if settings.org_daily_limits().get(metric) is None:
        return None
    column, _ = _DAILY[metric]
    return Read(
        f"SELECT {column} AS n FROM store_usage WHERE org = ? AND day = ?",
        (org, clock.today().isoformat()),
    )


def _refused_quota(used: list[dict[str, Any]], metric: str) -> None:
    """A `StoreError` (429) when what `_quota_read` read (`used`) reached `metric`'s quota."""
    from mendari import settings

    quota = settings.org_daily_limits().get(metric)
    if quota is None:
        return
    _, what = _DAILY[metric]
    if used and int(used[0]["n"] or 0) >= quota:
        raise StoreError(f"this organization has added its {quota} {what} for today", 429)


def _parts_of(db: Any, uploads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The parts of exactly `uploads` (rows the session's opening locked, by their `id`),
    locked after their uploads (one order: an upload, then its parts), in an unchained
    transaction, waited for the lock's bound at most (`FOR UPDATE`, not `NOWAIT`): every
    other writer of them locks the upload first, so none holds them once their uploads are
    locked. Keyed on those ids, never on a read of its own of which uploads are left: a read
    that chose them again could, in another snapshot, name other uploads than the ones locked,
    and drop their parts and not them."""
    if not uploads:
        return []
    ids = tuple(str(row["id"]) for row in uploads)
    marks = ", ".join("?" for _ in ids)
    locked = " FOR UPDATE" if db.kind == "postgres" else ""
    return [
        dict(row)
        for row in db.all(
            f"SELECT upload_id, n FROM store_upload_parts WHERE upload_id IN ({marks}){locked}",
            ids,
        )
    ]


def _dropped(uploads: list[dict[str, Any]], parts: list[dict[str, Any]]) -> list[Delete]:
    """The deletes of uploads (`id`) and their parts (`upload_id`, `n`), as the opening read and
    locked them: the parts', then the uploads'."""
    writes = []
    if parts:
        keys = tuple((str(part["upload_id"]), int(part["n"])) for part in parts)
        writes.append(Delete("store_upload_parts", ("upload_id", "n"), keys))
    if uploads:
        writes.append(Delete("store_uploads", ("id",), tuple((row["id"],) for row in uploads)))
    return writes


def prerequisites(mode: str) -> list[str]:
    """What the store needs that is missing, each found by running it, not by reading
    (LP-20's prompt): memberships mode (LP-12); a store agent on the bounded engine, whose rules
    stop at the CPU budget (LP-16); the statistics and the ledger answering pinned values
    (LP-10); and the canonical forms answering their pinned vectors (LP-11). Empty when the
    store may open."""
    missing = []
    if mode != "memberships":
        missing.append(f"memberships mode (LP-12): sign-in is in {mode} mode")
    missing += _bounded_problems() + _statistics_problems() + _canonical_problems()
    return missing


def _bounded_problems() -> list[str]:
    from mendari.core.origin import NOT_OWNED, bounded
    from mendari.core.patterns import OutOfTime, check_time, time_budget

    found = []
    if "store" not in NOT_OWNED or not bounded("store", "sha256:" + "0" * 64):
        found.append("LP-16: an agent from a store does not run on the bounded engine")
    try:
        with time_budget(0.0):
            check_time()
        found.append("LP-16: a bounded agent's rules do not stop at the CPU budget")
    except OutOfTime:
        pass
    return found


def _statistics_problems() -> list[str]:
    from mendari.evals import stats
    from mendari.evals.ledger import canonical

    found = []
    low, high = stats.clopper_pearson(1, 2)
    if (round(low, 4), round(high, 4)) != (0.0126, 0.9874):
        found.append("LP-10: the exact interval does not answer its pinned value")
    if stats.mcnemar_exact(0, 5) != 0.0625:
        found.append("LP-10: the exact McNemar test does not answer its pinned value")
    if canonical({"b": 1, "a": [2]}) != '{"a":[2],"b":1}':
        found.append("LP-10: the ledger's canonical JSON does not answer its pinned value")
    return found


def _canonical_problems() -> list[str]:
    from mendari.evals.canonical import NORM_VERSION, canonical_input, normalised_input

    found = []
    if canonical_input({"t": "A", "a": 1}) != '{"a":1,"t":"A"}':
        found.append("LP-11: the strict canonical form does not answer its pinned vector")
    if NORM_VERSION != "norm/v1" or normalised_input({"t": "Chest  PAIN, since Monday!"}) != (
        '{"t":"chest pain since monday"}'
    ):
        found.append("LP-11: the norm/v1 form does not answer its pinned vector")
    return found
