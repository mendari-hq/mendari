# SPDX-License-Identifier: Apache-2.0
"""Typed inputs and durable records for an offline activation rehearsal (ADR-0040).

No installed transitions, credential discovery, database access or default authority.
An image, catalog or evidence digest identifies bytes. Only the independent verifier
behind the adapter can attest to them. A preflight alone grants no permission.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from enum import StrEnum

from mendari.errors import MendariError


class ActivationError(MendariError):
    """Refusal. Never resume a previous image or infer the outcome from this error."""


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise ActivationError(reason)


def _identity(value: str) -> bool:
    return (
        type(value) is str and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9:._-]{0,127}", value) is not None
    )


def _digest(value: str) -> bool:
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _image(value: str) -> bool:
    return type(value) is str and value.startswith("sha256:") and _digest(value[7:])


@dataclass(frozen=True)
class Catalog:
    """Full writer mark, layout revision and lowercase SHA-256 of the exact catalog."""

    writer: str
    layout: int
    digest: str

    def __post_init__(self) -> None:
        _require(
            type(self.writer) is str
            and re.fullmatch(r"mendari-(engine|registry)/[1-9][0-9]{0,8}", self.writer) is not None
            and type(self.layout) is int
            and 0 <= self.layout < 10**9
            and _digest(self.digest),
            "Invalid activation catalog.",
        )


@dataclass(frozen=True)
class StorePlan:
    name: str
    before: Catalog
    after: Catalog

    def __post_init__(self) -> None:
        _require(
            type(self.name) is str
            and all(
                type(c) is Catalog and c.writer.partition("/")[0] == self.name
                for c in (self.before, self.after)
            ),
            "Wrong store in activation.",
        )
        # Expansion and ordinary catch-up migrations precede this operation.
        _require(
            self.before == self.after
            or int(self.after.writer.split("/")[1]) == int(self.before.writer.split("/")[1]) + 1,
            "Expected an unchanged catalog or the next writer.",
        )


@dataclass(frozen=True)
class PairedPreflight:
    """A checked dry run. The required stores come from deployment configuration,
    independently of which stores a direct and a serving connection actually find.
    """

    deployment_id: str
    database_id: str
    expected_stores: tuple[str, ...]
    predecessor: str
    candidate: str
    stores: tuple[StorePlan, ...]

    def __post_init__(self) -> None:
        _require(
            _identity(self.deployment_id)
            and _identity(self.database_id)
            and _image(self.predecessor)
            and _image(self.candidate)
            and self.candidate != self.predecessor,
            "Invalid deployment, database or image identity.",
        )
        _require(
            type(self.expected_stores) is tuple
            and self.expected_stores
            in (("mendari-engine",), ("mendari-registry",), ("mendari-engine", "mendari-registry"))
            and type(self.stores) is tuple
            and len(self.stores) == len(self.expected_stores)
            and all(type(s) is StorePlan for s in self.stores)
            and tuple(s.name for s in self.stores) == self.expected_stores,
            "Expected exactly the configured stores in migration order.",
        )


@dataclass(frozen=True)
class Evidence:
    """Pinned references to independently verified reports, including the quiescent
    backup manifest. All are required for the complete rehearsal, including both exits.
    """

    predecessor_suite: str
    drain: str
    backup: str
    parity: str
    restore_probe: str
    repair_probe: str

    def __post_init__(self) -> None:
        _require(all(_digest(d) for d in vars(self).values()), "Invalid activation evidence.")


@dataclass(frozen=True)
class Transition:
    report: PairedPreflight
    transition_id: str
    evidence: Evidence
    restore_database_id: str
    repair_image: str

    @classmethod
    def from_preflight(
        cls,
        report: PairedPreflight,
        *,
        transition_id: str,
        evidence: Evidence,
        restore_database_id: str,
        repair_image: str,
    ) -> Transition:
        return cls(report, transition_id, evidence, restore_database_id, repair_image)

    def __post_init__(self) -> None:
        _require(
            type(self.report) is PairedPreflight
            and type(self.evidence) is Evidence
            and _identity(self.transition_id)
            and _identity(self.restore_database_id)
            and self.restore_database_id != self.report.database_id
            and _image(self.repair_image)
            and self.repair_image not in (self.report.predecessor, self.report.candidate),
            "Invalid activation or recovery identity.",
        )

    @property
    def digest(self) -> str:
        """Pin the entire intent independently of the caller's stable transition id."""
        encoded = json.dumps(asdict(self), sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(b"mendari.activation/1\x00" + encoded).hexdigest()


class Goal(StrEnum):
    ACTIVATE = "activate"
    RETURN = "return"
    RESTORE = "restore"
    REPAIR = "repair"


class Step(StrEnum):
    FREEZE = "freeze"
    DRAIN = "drain"
    BACKUP = "backup"
    ENGINE = "mendari-engine"
    REGISTRY = "mendari-registry"
    VERIFY = "verify"
    ADMIT = "admit"
    SERVE = "serve"
    VERIFY_RETURN = "verify-return"
    SERVE_PREDECESSOR = "serve-predecessor"
    RESTORE = "restore"
    VERIFY_RESTORE = "verify-restore"
    SERVE_RESTORED = "serve-restored"
    ISOLATE_REPAIR = "isolate-repair"
    REPAIR = "repair"
    VERIFY_REPAIR = "verify-repair"
    SERVE_REPAIRED = "serve-repaired"


@dataclass(frozen=True)
class Lease:
    """Only the issuing authority measures time and decides current ownership."""

    transition_id: str
    digest: str
    run_id: str
    owner: str
    token: int
    expires: int

    def __post_init__(self) -> None:
        _require(
            _identity(self.transition_id)
            and _digest(self.digest)
            and _identity(self.run_id)
            and _identity(self.owner)
            and type(self.token) is int
            and self.token > 0
            and type(self.expires) is int
            and self.expires > 0,
            "Invalid activation lease.",
        )


@dataclass(frozen=True)
class Permit:
    """One issued envelope. The stable operation is the bound run and precise step.
    This value by itself is never authority. A receiver must consult the issuer.
    """

    lease: Lease
    step: Step
    nonce: int

    def __post_init__(self) -> None:
        _require(
            type(self.lease) is Lease
            and type(self.step) is Step
            and type(self.nonce) is int
            and self.nonce > 0,
            "Invalid activation permit.",
        )


@dataclass(frozen=True)
class Run:
    """A historical snapshot. Never cache it as a current access decision."""

    lease: Lease
    completed: tuple[Permit, ...] = ()
    pending: Permit | None = None
    serving: bool = False

    @property
    def steps(self) -> tuple[Step, ...]:
        return tuple(p.step for p in self.completed)

    @property
    def admitted(self) -> bool:
        # A cut at issue already precludes assuming that admission never happened.
        return Step.ADMIT in self.steps or (
            self.pending is not None and self.pending.step == Step.ADMIT
        )


@dataclass(frozen=True)
class Observed:
    """Independent readback. After restore the original catalogs stay visible.
    A receipt exists only if consumed atomically with its step's durable result.
    Each excluded store needs verified exclusion of every old writer and signer,
    including the unchanged peer. The drain report covers workers and sessions.
    """

    transition_id: str
    deployment_id: str
    database_id: str
    serving_database_id: str
    catalogs: tuple[Catalog, ...]
    image: str
    candidate: str
    evidence: Evidence
    excluded_stores: tuple[str, ...]
    frozen: bool
    drained: bool
    backup: str | None
    work_since_backup: bool
    admitted: bool
    restored_database_id: str | None
    restored_catalogs: tuple[Catalog, ...]
    receipts: tuple[Permit, ...]
