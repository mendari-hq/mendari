# SPDX-License-Identifier: Apache-2.0
"""Evidence for an interrupted one-machine restore, independent of either database.

The shell runs the file commands as the install owner without a network. Only
cut and inspect see the Compose environment and database, always read-only.
They get fixed fields, never a password, a filename to execute or a connection
string from the record. Works in the previous release's image too.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from importlib.util import find_spec
from typing import Any

import upgrade as site
from upgrade import Refused

PENDING = site.BACKUPS / ".restore-pending"
RECOVERY = site.BACKUPS / ".recover-pending"
HASH = r"[0-9a-f]{64}"
IMAGE = (
    rf"(?:[a-zA-Z0-9][a-zA-Z0-9:./_-]{{0,500}}@sha256:{HASH}|mendari-engine:site-[0-9a-f]{{12}})"
)
IDENTITY = rf"(?:{HASH}|-)"
MARKS = r"[1-9][0-9]{0,8}\.(?:0|[1-9][0-9]{0,8})"
CUT = rf"(?:0:-|[1-9][0-9]{{0,18}}:{HASH})"
STAMP = r"mendari-[0-9]{8}T[0-9]{6}Z"
BACKUP = STAMP + r"(?:-after-0\.5\.0)?\.dump"
SAFETY = STAMP + r"-after-0\.5\.0\.dump"
REASON = "restored from a backup"
KINDS = ["member", "oidc-pending", "pending", "session", "user"]


def require(ok: Any, why: str) -> None:
    if not ok:
        raise Refused(why)


def checked(value: str, pattern: str) -> str:
    require(re.fullmatch(pattern, value), "invalid restore evidence")
    return value


@dataclass(frozen=True)
class Rollback:
    """The confirmed rollback before a staged database exists.

    The verified upgrade note binds the exact binaries, database, settings
    and pre-upgrade dump. Keep that note intact. Record a separate stopped
    copy of the current side before staging the original dump.
    """

    name: str
    sha256: str
    upgrade: str
    request: str
    safety: str = "-"
    safety_sha256: str = "-"

    @property
    def line(self) -> str:
        return "site-rollback/1 " + " ".join(vars(self).values())

    def check(self) -> None:
        require(
            site.digest(site.NOTE, saving=False) == self.upgrade
            and site.digest(site.BACKUPS / checked(self.name, BACKUP), saving=False) == self.sha256
            and site.request_identity(site.file_settings()) == self.request,
            "the rollback record, original dump or input key changed",
        )
        if self.safety == "-":
            require(self.safety_sha256 == "-", "missing stopped backup")
        else:
            require(
                self.safety != self.name
                and site.digest(site.BACKUPS / checked(self.safety, SAFETY), saving=False)
                == self.safety_sha256,
                "the stopped rollback backup changed",
            )

    @classmethod
    def read(cls, raw: bytes | None = None) -> Rollback:
        if raw is None:
            raw = site.read_record(PENDING)
        cut = cls(*raw.decode("ascii").split()[1:])
        require(raw == (cut.line + "\n").encode(), "invalid rollback drain")
        cut.check()
        return cut


@dataclass(frozen=True)
class Plan:
    stamp: str
    name: str
    source: str
    source_id: str
    target: str
    target_id: str
    database: str
    staged: str
    before: str
    copy: str
    after: str
    mode: str
    origin: str
    engine_log: str
    registry_log: str
    audit: str
    registry: str
    old_origin: str
    registry_origin: str
    sha256: str
    upgrade: str
    safety: str = "-"
    safety_sha256: str = "-"
    request: str = "-"
    again: str = "-"

    def __post_init__(self) -> None:
        checked(self.stamp, r"[0-9]{20}")
        checked(self.name, BACKUP)
        for image in (self.source, self.target):
            checked(image, IMAGE)
        for image_id in (self.source_id, self.target_id):
            checked(image_id, "sha256:" + HASH)
        for identifier in (self.database, self.staged):
            checked(identifier, r"[0-9]{1,20}-[1-9][0-9]{0,9}")
        require(
            self.database != self.staged
            and self.database.split("-")[0] == self.staged.split("-")[0],
            "restore needs a different database on the same cluster",
        )
        for marks in (self.before, self.copy, self.after):
            checked(marks, MARKS)
        checked(self.engine_log, rf"{IDENTITY}\.{IDENTITY}")
        checked(self.registry_log, IDENTITY)
        checked(self.audit, CUT)
        checked(self.registry, rf"(?:{CUT}|-)")
        checked(self.old_origin, IDENTITY)
        checked(self.registry_origin, HASH if int(self.copy.split(".")[1]) >= 4 else "-")
        checked(self.mode, r"keep|fresh|none")
        checked(self.origin, "-" if self.mode == "none" else r"[A-Za-z0-9./:_\[\]-]{1,255}")
        require((self.mode == "keep") == (self.old_origin != "-"), "missing staged log evidence")
        if self.mode != "none":
            require(
                self.final_log != self.engine_log
                and site.commitment("origin", self.origin) != self.old_origin,
                "the new log needs a fresh name",
            )
        checked(self.sha256, HASH)
        checked(self.upgrade, IDENTITY)
        require(
            (self.source == self.target) == (self.upgrade == "-"),
            "restore and rollback evidence disagree",
        )
        if self.safety != "-":
            checked(self.safety, SAFETY)
            checked(self.safety_sha256, HASH)
            checked(self.request, IDENTITY)
            require(self.source != self.target and self.safety != self.name, "invalid safety dump")
        else:
            require(self.safety_sha256 == self.request == "-", "missing safety dump")
        # Whether the restore erases again what the replaced database had erased since the
        # backup. A rollback runs the older image, which the newer database's mark refuses.
        checked(self.again, r"-|erasures")
        require(self.again == "-" or self.source == self.target, "a rollback cannot erase again")

    @property
    def final_log(self) -> str:
        origin = site.commitment("origin", self.origin) if self.mode != "none" else "-"
        return self.engine_log.split(".")[0] + "." + origin

    @property
    def fields(self) -> dict[str, str]:
        data = asdict(self)
        # Preserve existing restore receipts and pending operations verbatim.
        if self.safety == "-":
            for field in ("safety", "safety_sha256", "request"):
                del data[field]
        if self.again == "-":
            del data["again"]
        return data

    @property
    def line(self) -> str:
        tag = "site-restore/2" if self.safety == "-" else "site-restore/3"
        if self.again != "-":
            tag = "site-restore/4"
        return tag + " " + " ".join(v for k, v in self.fields.items() if k != "again")

    @classmethod
    def parse(cls, line: str) -> Plan:
        tag, *values = line.split()
        plan = cls(*values, again="erasures" if tag == "site-restore/4" else "-")
        require(plan.line == line, "invalid restore intent")
        return plan

    def check_files(self, *, complete: bool = False, dump: bool = False) -> None:
        values = site.file_settings()
        installed = values.get("MENDARI_IMAGE")
        require(installed in (self.source, self.target), "different installed image")
        if self.source != self.target:
            other = self.source if installed == self.target else self.target
            require(values.get("MENDARI_IMAGE_PREVIOUS") == other, "different rollback images")
            require(site.digest(site.NOTE, saving=False) == self.upgrade, "different upgrade note")
        if self.safety != "-":
            require(site.request_identity(values) == self.request, "different input hash key")
            if dump:
                require(
                    site.digest(site.BACKUPS / self.safety, saving=False) == self.safety_sha256,
                    "the stopped rollback backup changed",
                )
        if dump:
            require(
                site.digest(site.BACKUPS / self.name, saving=False) == self.sha256,
                "the restore backup changed",
            )
        engine, registry = site.commitments(values)
        require(
            engine in (self.engine_log, self.final_log) and registry == self.registry_log,
            "different log identities",
        )
        if complete:
            require(
                installed == self.target and engine == self.final_log,
                "the restored image or its log name is not recorded",
            )

    @property
    def receipt(self) -> site.Path:
        return site.BACKUPS / f".restore-{self.stamp}.json"


def encode(record: dict[str, Any]) -> bytes:
    return (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()


def prepare(
    stamp: str,
    name: str,
    sha256: str,
    source: str,
    source_id: str,
    target: str,
    target_id: str,
    database: str,
    before: str,
    after: str,
    mode: str,
    engine_log: str,
    registry_log: str,
    cut: str,
    safety: str = "-",
) -> None:
    tag, staged, copy, audit, registry, old_origin, registry_origin = cut.split()
    require(tag == "site-cut/2", "missing staged database evidence")
    values = site.file_settings()
    require(
        values.get("MENDARI_IMAGE") == source
        and site.commitments(values) == (engine_log, registry_log),
        "the installed image or signing settings changed",
    )
    if int(copy.split(".")[1]) in (1, 2, 3) and int(after.split(".")[1]) >= 4:
        require(
            values.get("MENDARI_REGISTRY_LOG_ORIGIN", "").strip(),
            "restore cannot choose a registry identity automatically",
        )
    origin = "-"
    if mode != "none":
        from mendari.install import drawn_origin

        # Reserve a name once, outside the database, before the first swap.
        origin = drawn_origin(values.get("MENDARI_PUBLIC_URL", "")).rsplit("/", 1)[0]
        origin += "/" + secrets.token_hex(16)
    note = site.digest(site.NOTE, saving=True) if source != target else "-"
    safety_sha256 = request = "-"
    if safety != "-":
        rollback = Rollback.read()
        require(
            (rollback.name, rollback.sha256, rollback.upgrade, rollback.safety)
            == (name, sha256, note, safety),
            "staged restore does not match the confirmed rollback",
        )
        safety_sha256, request = rollback.safety_sha256, rollback.request
    plan = Plan(
        stamp,
        name,
        source,
        source_id,
        target,
        target_id,
        database,
        staged,
        before,
        copy,
        after,
        mode,
        origin,
        engine_log,
        registry_log,
        audit,
        registry,
        old_origin,
        registry_origin,
        sha256,
        note,
        safety,
        safety_sha256,
        request,
        "erasures" if source == target and find_spec("mendari.core.recovery") else "-",
    )
    plan.check_files(dump=True)
    site.sync(site.SITE / ".env")
    site.sync(site.SITE)
    site.publish(plan.receipt, encode({"plan": plan.fields, "progress": [], "status": "pending"}))
    # Switch from the drain to the staged plan atomically. A cut on either
    # side leaves one authoritative record and ordinary starts fenced.
    site.publish(PENDING, (plan.line + "\n").encode(), replace=safety != "-")


def load() -> tuple[Plan | Rollback, dict[str, Any]]:
    raw = site.read_record(PENDING)
    if raw.startswith(b"site-rollback/1 "):
        return Rollback.read(raw), {}
    plan = Plan.parse(raw.decode("ascii").removesuffix("\n"))
    require(raw == (plan.line + "\n").encode(), "invalid pending restore")
    content = site.read_record(plan.receipt)
    receipt = json.loads(content)
    require(
        set(receipt) == {"plan", "progress", "status"}
        and receipt["plan"] == plan.fields
        and receipt["status"] in ("pending", "verified")
        and isinstance(receipt["progress"], list)
        and encode(receipt) == content,
        "the restore evidence does not match the intent",
    )
    return plan, receipt


# The next operation follows from the facts read back, including when a command
# lost its reply. A prior observation cannot be undone by restoring an older DB.
STEPS = (
    "swap",
    "migrate",
    "reopen",
    "configure",
    "hold",
    "sessions",
    "erasures",
    "checkpoint",
    "ready",
)


def observe(action: str, line: str, answer: str) -> None:
    plan, receipt = load()
    if isinstance(plan, Rollback):
        raise Refused("no staged restore plan")
    require(plan.line == line, "the restore intent changed")
    tag, step, marks, audit, registry, hold = answer.split()
    require(tag == "site-state/1" and step in STEPS, "missing restore observation")
    observation = {
        "next": step,
        "marks": checked(marks, MARKS),
        "audit": checked(audit, CUT),
        "registry": checked(registry, rf"(?:{CUT}|-)"),
        "hold": checked(hold, r"-|[0-9a-f]{16}"),
    }
    progress = receipt["progress"]
    finished = action == "finish"
    plan.check_files(complete=step in STEPS[STEPS.index("hold") :], dump=finished)
    site.sync(site.SITE / ".env")
    site.sync(site.SITE)
    if finished:
        require(
            step == "ready" and progress and progress[-1] == observation,
            "restore verification is incomplete",
        )
        receipt["status"] = "verified"
    elif not progress or progress[-1] != observation:
        require(receipt["status"] == "pending", "a verified restore changed")
        if progress:
            prior = progress[-1]
            require(
                STEPS.index(prior["next"]) < STEPS.index(step)
                or (prior["next"] == step == "migrate" and prior["marks"] == plan.copy)
                # Cut between two parts of the erasures, or after the ones the recovery journal
                # asked for and before the checkpoint: `next_step` read every event added.
                or (
                    plan.again != "-"
                    and prior["next"] == step
                    and step in ("erasures", "checkpoint")
                    and int(prior["audit"].split(":")[0]) < int(audit.split(":")[0])
                ),
                "restore evidence changed or went backwards",
            )
            require(prior["hold"] in ("-", hold), "the restore hold changed")
        else:
            require(step == "swap", "no record of preparing the swap")
        progress.append(observation)
    site.publish(plan.receipt, encode(receipt), replace=True)
    if finished:
        # Only the durable, verified receipt and durable final settings permit a start.
        PENDING.unlink()
        site.sync(site.BACKUPS)


def marks_of(db: Any) -> str:
    from mendari.core.audit import ENGINE_SCHEMA
    from mendari.hub.registry import REGISTRY_SCHEMA

    engine = site.observed(db, ENGINE_SCHEMA)
    registry = site.observed(db, REGISTRY_SCHEMA)
    require(
        engine and site.registry_history(db, registry) == "unsigned",
        "cannot prove the registry has never signed; keep the databases and repair forward",
    )
    if registry >= 4:
        site.check_log(db, registry=True)
    return f"{engine}.{registry}"


def head(db: Any, table: str) -> str:
    row = db.one(f"SELECT seq, hash FROM {table} ORDER BY seq DESC LIMIT 1")
    return "0:-" if not row else checked(f"{row['seq']}:{row['hash']}", CUT)


def anchor(db: Any, table: str, cut: str) -> int:
    position, digest = cut.split(":")
    seq = int(position)
    if seq:
        row = db.one(f"SELECT hash FROM {table} WHERE seq = ?", (seq,))
        require(row and row["hash"] == digest, "the staged chain no longer matches the restore")
    return seq


def engine_origin(db: Any) -> str:
    row = db.one("SELECT value FROM settings WHERE name = 'log.origin'")
    return row["value"] if row else ""


def registry_identity(db: Any, marks: str) -> str:
    """An unsigned registry still has a permanent name, even if it chose one itself."""
    if int(marks.split(".")[1]) < 4:
        return "-"
    row = db.one("SELECT value FROM hub_meta WHERE key = 'log.origin'")
    require(row and row["value"], "missing registry origin")
    return site.commitment("registry-origin", row["value"])


def capture(name: str) -> str:
    from mendari import __version__

    with site.snapshot(name) as (db, key, _, live):
        require(not live, "the staged database is the live one")
        marks = marks_of(db)
        # A published predecessor refuses the hold on a never-used store.
        # Detect that before swapping, while the original can still serve.
        if __version__ in {"0.1.0", "0.1.1", "0.1.2", "0.2.0"}:
            require(
                any(
                    db.one(f"SELECT 1 FROM {table} LIMIT 1")
                    for table in ("decisions", "deployments", "automation_holds")
                ),
                "this release cannot hold automation on a never-used backup",
            )
        audit = head(db, "audit_events")
        registry = "-" if marks.endswith(".0") else head(db, "hub_events")
        origin = site.commitment("origin", engine_origin(db))
        peer = registry_identity(db, marks)
    if peer != "-":
        with site.snapshot() as (db, _, _, _):
            current = registry_identity(db, marks_of(db))
            require(current in ("-", peer), "the staged registry has a different origin")
    return f"site-cut/2 {key} {marks} {audit} {registry} {origin} {peer}"


def erased_again(kept: Any, db: Any, since: int, end: str) -> tuple[bool, dict[str, Any]]:
    """Whether the restored database still keeps what the replaced one had erased, and its last
    event, once every event after the sign-out is one of those erasures. `end`, the backup's last
    event, is where the two are compared from, as the command and the last check are told: another
    event of the replaced trail can be on a damaged page. A backup of another
    database (a new machine's first restore) shares no history with the replaced one, which then
    says nothing of it, and so does one whose audit trail cannot be read: a damaged database is a
    reason to restore, and must not keep the restore from ending. No event may then follow the
    sign-out but what the store's recovery journal, where it has one, knew was erased
    (`mendari-site` asks it before the checkpoint). An item the replaced one lacks and no event
    there names, a lost table's say, stays: the restore can be what brings it back, and its end
    lists such items for a person."""
    from mendari.core.recovery import erasures
    from mendari.errors import ErasuresUnproven

    last = db.one("SELECT seq, hash FROM audit_events ORDER BY seq DESC LIMIT 1")
    try:
        try:
            erasures.only_these(kept, db, since, end)
            return bool(erasures.compare(kept, db, end).pending), last
        except erasures.KeptSaysNothing:
            erasures.only_these(None, db, since)
            return False, last
    except ErasuresUnproven as error:
        raise Refused(error.args[0]) from None


def next_step(
    db: Any, plan: Plan, marks: str, engine: str, replaced: Any = None
) -> tuple[str, str]:
    """Only the restore's own exact suffix may extend the staged engine chain. `replaced` opens
    the database that was replaced, read-only, for a plan that erases again from it.

    Migrations write no engine event. A reopening, hold and session invalidation
    each commit their evidence in the same transaction as their change. Require
    the effect too. Sequence numbers may skip after a rolled-back transaction.
    """
    seq = anchor(db, "audit_events", plan.audit)
    if plan.registry != "-":
        anchor(db, "hub_events", plan.registry)
        if plan.copy.split(".")[1] == plan.after.split(".")[1]:
            require(head(db, "hub_events") == plan.registry, "unexpected registry writes")
    rows = db.all(
        "SELECT seq, event, substr(payload, 1, 4097) AS payload, hash FROM audit_events "
        "WHERE seq > ? ORDER BY seq LIMIT 4",
        (seq,),
    )
    if plan.again != "-":
        # The erasures made again follow the sign-out: `erased_again` reads them.
        rows = rows[: 3 if plan.mode == "keep" else 2]
    if marks != plan.after:
        intermediate = plan.after.split(".")[0] + "." + plan.copy.split(".")[1]
        require(marks in (plan.copy, intermediate) and not rows, "unexpected migration state")
        return "migrate", "-"

    def event(kind: str) -> dict[str, Any]:
        row = rows.pop(0)
        require(
            row["event"] == kind and len(row["payload"]) <= 4096,
            "unexpected event after the restore point",
        )
        body = json.loads(row["payload"])
        require(isinstance(body, dict), "invalid restore event")
        return body

    origin = engine_origin(db)
    if plan.mode == "keep":
        if not rows:
            require(
                site.commitment("origin", origin) == plan.old_origin,
                "cannot establish which log was reopened",
            )
            return "reopen", "-"
        opened = event("log.reopened")
        require(
            opened["origin"] == plan.origin
            and site.commitment("origin", opened["previous"]) == plan.old_origin,
            "another log was reopened",
        )
    if plan.mode != "none":
        bridge = db.one("SELECT seq FROM log_leaves WHERE leaf = 0")
        require(
            origin == plan.origin
            and bridge
            and bridge["seq"] == seq
            and not db.one("SELECT 1 FROM log_heads LIMIT 1")
            and not db.one("SELECT 1 FROM settings WHERE name = 'log.root'"),
            "invalid bridge or unexpected signing on the restored log",
        )
    else:
        require(not origin, "the previous release cannot reopen this log")
    if engine != plan.final_log:
        require(not rows, "the recorded log identity changed after the hold")
        return "configure", "-"
    if not rows:
        return "hold", "-"
    held = event("automation.held")
    hold = checked(held["id"], r"[0-9a-f]{16}")
    require(
        held["reason"] == REASON
        and db.one(
            "SELECT 1 FROM automation_holds WHERE id = ? AND org IS NULL AND agent_id IS NULL "
            "AND agent_digest IS NULL AND lifted_at IS NULL AND reason = ?",
            (hold, REASON),
        ),
        "the restore hold is missing or no longer covers all automation",
    )
    if not rows:
        return "sessions", hold
    last = rows[0]
    ended = event("sessions.ended")
    require(
        not rows
        and ended["reason"] == REASON
        and ended["kinds"] == KINDS
        and not db.one(
            "SELECT 1 FROM smart_sessions WHERE kind IN (?,?,?,?,?) LIMIT 1", tuple(KINDS)
        ),
        "sign-out of all restored sessions could not be confirmed",
    )
    if plan.again != "-":
        with replaced() as kept:
            pending, last = erased_again(kept, db, last["seq"], plan.audit)
        if pending:
            return "erasures", hold
    checkpoint = db.one("SELECT hash FROM audit_checkpoints WHERE seq = ?", (last["seq"],))
    if not checkpoint:
        return "checkpoint", hold
    require(checkpoint["hash"] == last["hash"], "the restore checkpoint has a different head")
    return "ready", hold


def inspect(plan: Plan) -> str:
    engine, registry = site.commitments(os.environ)
    if plan.safety != "-":
        require(site.request_identity(os.environ) == plan.request, "different input hash key")
    require(
        engine in (plan.engine_log, plan.final_log) and registry == plan.registry_log,
        "different Compose log identities",
    )
    staged = "mendari_restore_" + plan.stamp
    kept = "mendari_before_" + plan.stamp
    with site.snapshot() as (db, active, _, _):
        marks = marks_of(db)
        other = {
            row["datname"]: str(row["oid"])
            for row in db.all(
                "SELECT datname, oid FROM pg_database WHERE datname IN (?, ?)", (staged, kept)
            )
        }
        if active == plan.staged:
            if plan.registry_origin != "-":
                require(
                    registry_identity(db, marks) == plan.registry_origin,
                    "the restored registry has a different origin",
                )
            require(
                other == {kept: plan.database.split("-")[1]},
                "the original database is not under its retained name",
            )

            @contextmanager
            def replaced() -> Iterator[Any]:
                with site.snapshot(kept) as (before, identity, _, _):
                    require(identity == plan.database, "the replaced database changed")
                    yield before

            step, hold = next_step(db, plan, marks, engine, replaced)
            audit = head(db, "audit_events")
            hub = "-" if marks.endswith(".0") else head(db, "hub_events")
            return f"site-state/1 {step} {marks} {audit} {hub} {hold}"
        require(
            active == plan.database
            and marks == plan.before
            and engine == plan.engine_log
            and other == {staged: plan.staged.split("-")[1]},
            "the swap result is uncertain; preserve the original and staged databases",
        )
    # No connection to either database can remain open while renaming them.
    require(
        capture(staged)
        == (
            f"site-cut/2 {plan.staged} {plan.copy} {plan.audit} {plan.registry} "
            f"{plan.old_origin} {plan.registry_origin}"
        ),
        "the staged database changed before swap",
    )
    return f"site-state/1 swap {marks} {plan.audit} {plan.registry} -"


def backup_digest(name: str, reader: str) -> str:
    """Even a renamed rollback copy can carry retry records an older reader misreads."""
    checked(reader, "legacy|current")
    refusal = "this backup may contain newer retry records. Use the newer image."
    if reader == "legacy":
        require(not re.fullmatch(SAFETY, name), refusal)
    checksum = site.digest(site.BACKUPS / checked(name, BACKUP), saving=True)
    if reader == "legacy":
        for receipt in site.BACKUPS.glob(".restore-*.json"):
            if re.fullmatch(r"\.restore-[0-9]{20}\.json", receipt.name):
                plan = json.loads(site.read_record(receipt))["plan"]
                require(plan.get("safety_sha256") != checksum, refusal)
    return checksum


# -- a recovery from the continuous archive (`mendari-site recover`) ---------------------------


@dataclass(frozen=True)
class Recovery:
    """The archive's copies a recovery puts back, bound before anything is replaced: `tail`, all
    the archive held, which stands for a database that was `lost`, and `chosen`, what is restored
    over it. With the database still there (`live`) both name the one copy."""

    mode: str
    tail: str
    tail_sha256: str
    chosen: str
    chosen_sha256: str

    @property
    def line(self) -> str:
        return "site-recover/1 " + " ".join(vars(self).values())

    def check(self) -> None:
        checked(self.mode, "live|lost")
        for name, sha256 in (
            (self.tail, self.tail_sha256),
            (self.chosen, self.chosen_sha256),
        ):
            require(
                site.digest(site.BACKUPS / checked(name, BACKUP), saving=False) == sha256,
                "the archive's copy changed",
            )

    @classmethod
    def read(cls) -> Recovery:
        raw = site.read_record(RECOVERY)
        found = cls(*raw.decode("ascii").split()[1:])
        require(raw == (found.line + "\n").encode(), "invalid recovery record")
        found.check()
        return found

    @property
    def restored(self) -> bool:
        """Whether the restore it runs has ended: its receipt says so, and none is pending."""
        if os.path.lexists(PENDING):
            return False
        for receipt in site.BACKUPS.glob(".restore-*.json"):
            found = json.loads(site.read_record(receipt))
            plan = found["plan"]
            same = (plan["name"], plan["sha256"]) == (self.chosen, self.chosen_sha256)
            if same and found["status"] == "verified":
                return True
        return False


def new_password() -> None:
    """Another password for the database, in .env alone: every other line as it was."""
    path = site.SITE / ".env"
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    from mendari.install import parse

    held = [n for n, line in enumerate(lines) if line.startswith("POSTGRES_PASSWORD=")]
    # And no other line Compose reads as it (`export POSTGRES_PASSWORD=`, one indented), which
    # would keep the engine on a password the database no longer has.
    named = [n for n, line in enumerate(lines) if "POSTGRES_PASSWORD" in parse(line)]
    require(len(held) == 1 and named == held, "no single database password in .env")
    lines[held[0]] = f"POSTGRES_PASSWORD={secrets.token_hex(24)}\n"
    site.publish(path, "".join(lines).encode(), replace=True)


def begin_recovery(mode: str, tail: str, chosen: str) -> None:
    require(not os.path.lexists(PENDING), "a restore is pending")
    values = site.file_settings()
    if mode == "lost":
        # A registry that could sign may have signed after the archive's last moment, and
        # nothing is left to ask. With a database still there the restore asks it.
        signers = ("LOG_KEY", "LOG_NEXT_KEY", "SIGNING_KEY")
        require(
            not any(values.get("MENDARI_REGISTRY_" + name, "").strip() for name in signers),
            "this registry signs, and its last statements cannot be read from a lost database; "
            "preserve the archive and repair forward",
        )
    names = [checked(name, STAMP + r"\.dump") for name in (tail, chosen)]
    sums = [site.digest(site.BACKUPS / name, saving=True) for name in names]
    recovery = Recovery(mode, names[0], sums[0], names[1], sums[1])
    recovery.check()
    if mode == "lost":
        # Before the new server is made, which takes it. Cut after this and before the record,
        # it is only changed again.
        new_password()
    site.publish(RECOVERY, (recovery.line + "\n").encode())


def recover(action: str, *args: str) -> None:
    if action == "recover-begin":
        begin_recovery(*args)
    elif action == "recover-load":
        found = Recovery.read()
        site.sync(site.SITE / ".env")
        site.sync(site.SITE)
        state = "restored" if found.restored else "open"
        print("site-recover/1", found.mode, found.tail, found.chosen, state)
        return
    elif action == "recover-password":
        # Another password, in .env alone: the site script sets it in the server through the
        # database's own psql, so that no process here shows it or takes it as an argument. Cut in
        # between, the recovery's record has the resumed command do both again.
        require(Recovery.read().mode == "live", "no recovery over a live database")
        new_password()
    elif action in ("recover-finish", "recover-withdraw"):
        found = Recovery.read()
        finished = found.restored
        require(
            finished if action == "recover-finish" else found.mode == "live" and not finished,
            "the recovery has not ended",
        )
        require(not os.path.lexists(PENDING), "a restore is pending")
        RECOVERY.unlink()
        site.sync(site.BACKUPS)
    else:
        raise Refused("unknown recovery operation")
    print("site-restore/1", action)


def main(action: str, *args: str) -> None:
    if action.startswith("recover-"):
        recover(action, *args)
    elif action == "cut":
        print(capture(*args))
    elif action == "inspect":
        print(inspect(Plan.parse(*args)))
    elif action == "backup":
        print("site-backup/1", backup_digest(*args), f"{secrets.randbelow(10**6):06d}")
    elif action == "load":
        plan, _ = load()
        if not isinstance(plan, Rollback):
            plan.check_files(dump=True)
        # The wrapper may just have replaced the rollback image setting.
        # Both the file and its directory must survive the database swap.
        site.sync(site.SITE / ".env")
        site.sync(site.SITE)
        site.sync(site.BACKUPS)
        print(plan.line)
    else:
        if action == "drain":
            name, checksum, request = args
            rollback = Rollback(name, checksum, site.digest(site.NOTE, saving=True), request)
            rollback.check()
            site.sync(site.SITE / ".env")
            site.sync(site.SITE)
            site.publish(PENDING, (rollback.line + "\n").encode())
        elif action == "safety":
            (safety,) = args
            rollback = Rollback.read()
            require(rollback.safety == "-" and safety != rollback.name, "unexpected safety dump")
            checksum = site.digest(site.BACKUPS / checked(safety, SAFETY), saving=True)
            saved = replace(rollback, safety=safety, safety_sha256=checksum)
            site.publish(PENDING, (saved.line + "\n").encode(), replace=True)
        elif action == "decline":
            # A signed original must be repaired forward. Only a confirmed
            # pre-swap drain can be withdrawn, never a staged restore plan.
            (line,) = args
            rollback = Rollback.read()
            require(rollback.line == line, "the pending rollback changed")
            evidence = (line + "\n").encode()
            archive = site.BACKUPS / (".restore-declined-" + site.commitment("rollback", line))
            if not archive.exists():
                site.publish(archive, evidence)
            require(site.read_record(archive) == evidence, "the saved rollback intent changed")
            site.sync(site.BACKUPS)
            PENDING.unlink()
            site.sync(site.BACKUPS)
        elif action == "prepare":
            prepare(*args)
        elif action in ("observe", "finish"):
            observe(action, *args)
        else:
            raise Refused("unknown restore operation")
        print("site-restore/1", action)


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except Refused as error:
        sys.exit(f"site restore: {error}")
    except Exception as error:
        # Driver errors and file contents can include secrets.
        sys.exit(f"site restore: check failed ({type(error).__name__})")
