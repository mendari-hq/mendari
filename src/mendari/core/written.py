# SPDX-License-Identifier: Apache-2.0
"""Grading rounds of written output (ADR-0025): clinicians grade, blind, a sample of what an
agent wrote in one run, in the console; closing the round computes the report and erases the
texts.

A round is made from a run (`evals/written.py` `run`): the run's ledger (hashes and the judge's
grades, no text) is kept whole, and a seeded sample of its outputs is kept to grade, each text
with the context a grader reads beside it. Those follow notes (`core/phi.py`): sealed under the
PHI key in mode `encrypt`, bound to their own row; kept in the clear in `off`, never in a
protected database; refused in `hash`, which keeps no patient text.

Each sampled item goes to one grader, and a seeded share of them (one in four unless said) also
to a second, different grader. Graders hold the `labeller` role, and whoever administers the
organization is never assigned (`accounts.CURATING`: separation of duties).

Blindness:

- A grader's next item (`next_item`) is the assignment's id, the rubric's text, the context and
  the written text. Nothing else: not the judge's grade, not another grader's, not the agent's
  answers, not which items are graded twice.
- The judge's grades are in the round's ledger, which no grader's read opens.
- One submission per assignment, never changed (`record_grades`). The answer is how many
  remain, never how the grade compares.
- Nothing compares anyone until the round closes: the report is computed by `close` and exists
  nowhere before.

Chained under `written:<round id>`, each naming the round's organization: the round's making,
each assignment, each showing of an item to its grader (before it is returned), each grade as a
salted commitment, the closing and any erasure by retention. Ids, hashes and counts only.

Closing (`close`) ends the open assignments, computes the report from the ledger and the grades
(grader: the person's user id), stores it, and erases every text the round still keeps. Grades
and ids remain.

What a round stores is held to what the chain committed to. The round's seed and its ledger's
id are fixed when it is made and chained (`written.round_created`), so nobody chooses the
bootstrap's draws once grades exist, and a ledger changed since (its floors, the judge's
grades) closes nothing. A closed round's report is served only while its hash is the one its
`written.round_closed` chained (`rounds`), and `AuditStore.verify` checks every round's ledger
and rubric, every closed round's report and every stored grade's commitment and grader
(`check_stored`)."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal

from mendari.core import accounts, ids
from mendari.core.audit import (
    SALT_BYTES,
    AuditStore,
    _canonical,
    _commitment_salt,
    _now,
    _parsed,
    usage_insert,
)
from mendari.core.db import Insert, Read, Update, Write
from mendari.core.idempotency import KeyRow, Replay
from mendari.core.recovery.records import (
    CLOSING_A_ROUND,
    RESTORE_ID,
    WITHHELD,
    Asked,
    Recorded,
)
from mendari.errors import LabelError, MendariError, NoAssignment, Unavailable
from mendari.evals import stats, written

if TYPE_CHECKING:
    from mendari.core.agent import Agent
    from mendari.core.db import Session

OPEN, CLOSING, CLOSED = "open", "closing", "closed"
MAX_ITEMS = 2_000  # the outputs one round keeps to grade
# What one item keeps of its context, at most, as canonical JSON (a case's input, beside the text
# a grader reads): an item past it is refused when the round is made.
MAX_CONTEXT_BYTES = 64 * 1024
# What a round's making writes, at most: its items as kept (sealed under `encrypt`), its ledger
# and its header. One write under the chain's lock (`core/db.py` `ROUND_BYTES`, this and its
# ids, events and usage): a round past it is refused when it is made, before the lock.
MAX_ROUND_BYTES = 16 * 1024 * 1024
# The assignments one session of `assign` writes, with their events: a round's 4,000 at most
# (`MAX_ITEMS`, each graded twice) are written in parts, each well within one write's
# parameters and bytes (`core/db.py` `MAX_WRITE_PARAMETERS`, `LOCK_WRITE_BYTES`).
ASSIGN_PART = 500
DOUBLE = 0.25  # the share of a round's items a second grader also grades, unless said
_GRADE_PREFIX = b"mendari-written-grade-ref-v1\x00"


class NoRound(MendariError):
    """A grading round that is unknown, or another organization's: one answer for both."""


NO_ROUND = "no such grading round"
# What a round says of itself where its state needs a word (`rounds`, `progress`).
CLOSING_NOTE = (
    "closing: its assignments are ended and its report is not stored yet. Run `mendari written "
    "round close` on it again to finish; until then it takes no assignment and no grade"
)
REPORT_MISMATCH = "its stored report does not match the audit trail, so it is not shown"
# One refusal for an assignment that is unknown, another grader's, another organization's or no
# longer open (`NoAssignment`, a `404` on a grader's route, as an id that names nothing is).
NO_ASSIGNMENT = "no open assignment of this labeller has that id"


def check_user_id(user: Any) -> str:
    """`user` when it is a person's user id (`accounts.person_id`); a `MendariError` that never
    repeats what was given otherwise."""
    if not (isinstance(user, str) and accounts.USER_ID.fullmatch(user)):
        raise MendariError(
            "a labeller is named by their user id (user: and 16 hex digits), as the members "
            "list shows it"
        )
    return user


def user_ids(labellers: Sequence[str], *, at_least: int) -> list[str]:
    """The labellers given, each a user id, sorted and each once; at least `at_least` of them."""
    if isinstance(labellers, str):
        labellers = [labellers]
    users = sorted({check_user_id(user) for user in labellers})
    if len(users) < at_least:
        raise MendariError(f"give at least {at_least} different labellers (their user ids)")
    return users


_MEMBERSHIP = (
    "SELECT id, roles FROM memberships WHERE org = ? AND user_id = ? AND removed_at IS NULL"
)


def labeller_membership(db: Session, org: str, user_id: str) -> Mapping[str, Any] | None:
    """`user_id`'s membership of `org` in force when it holds the `labeller` role and no role
    that administers the organization (`accounts.CURATING`); None otherwise."""
    return _labeller(db.one(_MEMBERSHIP, (org, user_id)))


def _labeller(row: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    """`labeller_membership` of a membership in force already read (`row`: its `id` and
    `roles`, None for none)."""
    if row is None:
        return None
    roles = set(json.loads(row["roles"]))
    if accounts.LABELLER not in roles or roles & set(accounts.CURATING):
        return None
    return row


def labeller_in(db: Session, org: str, user: str) -> str:
    """The id of the membership `user` grades `org`'s rounds on; a `MendariError` saying why not:
    they administer `org` (separation of duties), or hold no labeller role there."""
    return _labeller_id(db.one(_MEMBERSHIP, (org, user)), org, user)


def _labeller_id(row: Mapping[str, Any] | None, org: str, user: str) -> str:
    """`labeller_in` of `user`'s membership in force already read (`row`, None for none)."""
    roles = set(json.loads(row["roles"])) if row is not None else set()
    if roles & set(accounts.CURATING):
        raise MendariError(
            f"{user} administers {org}: who manages the organization is never assigned its items"
        )
    if row is None or accounts.LABELLER not in roles:
        raise MendariError(f"{user} holds no labeller role on a membership in force in {org}")
    return str(row["id"])


def ledger_id(stored: str) -> str:
    """The id of a ledger as a round stores it (its text): the SHA-256 of its bytes, as
    `WrittenLedger.id` is, and as `written.round_created` chains it."""
    return "sha256:" + hashlib.sha256(stored.encode("utf-8")).hexdigest()


def report_hash(report: Any) -> str | None:
    """The hash of a stored report's result, recomputed from the report itself (everything but
    its `run` and its own `result_sha256`); None for what is no report."""
    if not isinstance(report, dict):
        return None
    found = {key: value for key, value in report.items() if key not in ("run", "result_sha256")}
    try:
        return written.result_sha256(found)
    except (TypeError, ValueError):
        return None


def check_stored(
    events: Sequence[Mapping[str, Any]],
    rounds: Mapping[str, Mapping[str, Any]],
    assignments: Mapping[str, Mapping[str, Any]],
    items: Mapping[str, str],
) -> tuple[int | None, dict[str, int]]:
    """What the rounds' rows hold, against what the chain committed to (`AuditStore.verify`):
    each round's stored ledger, rubric and header against what its `written.round_created`
    chained (`_as_made`), each stored grade against the commitment its `written.graded`
    chained, and its round, item and grader against that event's, each closed round's stored
    report against the hash its `written.round_closed` chained, and no round, stored grade or
    closed round without its event. `events`: the chain's `written.round_created`,
    `written.graded` and `written.round_closed`, in order; `rounds` and `assignments` by id;
    `items`: an item row's id to its item id. The `seq` of the first event its row does not
    match (0: a row no event accounts for), or None; and what was checked, counted (closed
    rounds and grades). Total: an event's payload, or a row's ledger, header, grades or report,
    that is not the JSON it must be fails there, never raises (`verify`, AC-11)."""
    counts = {"rounds": 0, "grades": 0}
    made: set[str] = set()
    graded: set[str] = set()
    closed: set[str] = set()
    for event in events:
        payload = _parsed(event["payload"])
        seq = int(event["seq"])
        if not isinstance(payload, dict):
            return seq, counts
        if event["event"] == "written.round_created":
            round_id = str(payload.get("round"))
            row = rounds.get(round_id)
            if row is None or not _as_made(row, payload):
                return seq, counts
            made.add(round_id)
        elif event["event"] == "written.graded":
            assignment = str(payload.get("assignment"))
            row = assignments.get(assignment)
            ref = payload.get("grade_ref")
            body = _parsed(row["grades"]) if row else None
            if row is None or not isinstance(body, dict) or not isinstance(ref, Mapping):
                return seq, counts
            salt = _commitment_salt(body.get("salt"))
            values = body.get("values") or {}
            if salt is None or not isinstance(values, Mapping):
                return seq, counts
            item = items.get(str(row["item_id"]), "")
            said = grade_ref(salt, str(row["round_id"]), item, assignment, values)
            # The commitment holds no grader: whose grade it is, is the event's own word.
            chained = (payload.get("round"), payload.get("item"), payload.get("grader"))
            if said != ref.get("sha256") or chained != (row["round_id"], item, row["user_id"]):
                return seq, counts
            graded.add(assignment)
            counts["grades"] += 1
        else:
            round_id = str(payload.get("round"))
            row = rounds.get(round_id)
            stored = _parsed(row["report"]) if row and row["report"] else None
            if row is None or row["state"] != CLOSED:
                return seq, counts
            digest = payload.get("report_sha256")
            # A report nothing reads hashes as None: only a hash the event holds can match.
            if not isinstance(digest, str) or report_hash(stored) != digest:
                return seq, counts
            closed.add(round_id)
            counts["rounds"] += 1
    unchained = any(
        row["grades"] is not None and key not in graded for key, row in assignments.items()
    )
    unclosed = any(
        key not in made
        or ((row["state"] == CLOSED or row["report"] is not None) and key not in closed)
        for key, row in rounds.items()
    )
    return (0 if unchained or unclosed else None), counts


def _as_made(row: Mapping[str, Any], made: Mapping[str, Any]) -> bool:
    """Whether a round's row holds what its making chained (`made`): the ledger, by its id, and
    the rubric, by its hash, with a header (what a grade is recorded against, which nothing
    chains) of that rubric and of the ledger's criteria and levels. The ledger's floors and the
    judge's grades decide the round's report, so a ledger edited while the round is open is
    found here, not first when it is closed."""
    stored = row["ledger"]
    if not isinstance(stored, str) or ledger_id(stored) != made.get("ledger"):
        return False
    if row["rubric_sha256"] != made.get("rubric_sha256"):
        return False
    header = _parsed(row["header"])
    try:
        rubric = _parsed(stored.split("\n", 1)[0])["rubric"]
        shown = {key: [level for level, _ in c["levels"]] for key, c in header["criteria"].items()}
        scales = {key: scale["levels"] for key, scale in rubric["criteria"].items()}
    except (ValueError, TypeError, KeyError, AttributeError):
        return False
    return header.get("rubric_sha256") == row["rubric_sha256"] and shown == scales


def grade_ref(
    salt: bytes, round_id: str, item: str, assignment_id: str, values: Mapping[str, str]
) -> str:
    """What the chain holds of one grade: a SHA-256, under the grade's own salt, of the round,
    the item, the assignment and the levels given. It commits to the grade without showing it."""
    said = {"round": round_id, "item": item, "assignment": assignment_id, "values": dict(values)}
    return hashlib.sha256(_GRADE_PREFIX + salt + _canonical(said).encode()).hexdigest()


def rubric_header(agent: Agent, rubric_name: str) -> dict[str, Any]:
    """What a round keeps of its rubric, in the clear: the manifest's own words, as a grader
    reads them (`next_item`), and the hash grades are bound to."""
    manifest = agent.manifest
    rubric = manifest.rubrics[rubric_name]
    output = manifest.outputs[rubric.output]
    return {
        "rubric": rubric_name,
        "rubric_sha256": written.rubric_sha256(manifest, rubric_name),
        "output": {"name": rubric.output, "description": output.description},
        "context_fields": list(rubric.context_fields),
        "criteria": {
            key: {
                "type": criterion.type,
                "instructions": criterion.instructions,
                "display": criterion.display,
                "names": dict(criterion.names),
                "levels": [[level, criterion.criteria[level]] for level, _ in criterion.scale()],
                "pass_from": criterion.passing(),
                "must_pass": criterion.must_pass,
            }
            for key, criterion in rubric.criteria.items()
        },
    }


def _grades_problem(values: Any, criteria: Mapping[str, Sequence[str]]) -> str | None:
    """Why `values` are not grades of a rubric with `criteria` (each with its levels): a
    criterion it does not have, one ungraded, or a grade not among a criterion's levels. It
    names criteria (the manifest's own), never a value given."""
    if not isinstance(values, Mapping):
        return "grades are a mapping of each criterion to one of its levels"
    if any(key not in criteria for key in values):
        return "grades name a criterion this rubric does not have"
    ungraded = [key for key in criteria if key not in values]
    if ungraded:
        return f"grades answer every criterion: {', '.join(ungraded)} ungraded"
    for key, levels in criteria.items():
        given = values[key]
        if not isinstance(given, str) or given not in levels:
            return f"grades.{key} is not one of its levels"
    return None


def _ranked(seed: int, *parts: str) -> str:
    """A seeded rank for a draw: the same on every machine and Python, whatever its `random`."""
    return hashlib.sha256("\x00".join((str(seed), *parts)).encode()).hexdigest()


def _is_uuid(value: Any) -> bool:
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _seed_of(created: Mapping[str, Any]) -> int:
    """The seed a round's `written.round_created` chained (0 for one chained without one)."""
    seed = created.get("seed")
    return seed if isinstance(seed, int) and not isinstance(seed, bool) and seed >= 0 else 0


def _bytes(text: str) -> int:
    return len(text.encode("utf-8"))


# The id of a person's membership of an organization in force (`org`, `user_id`).
_MEMBERSHIP_ID = "SELECT id FROM memberships WHERE org = ? AND user_id = ? AND removed_at IS NULL"


def _round_read(round_id: str) -> Read:
    """A round's row, by its id (a UUID)."""
    return Read("SELECT * FROM written_rounds WHERE id = ?", (round_id,))


def _round_of(rows: Sequence[Mapping[str, Any]], org: str | None) -> dict[str, Any]:
    """The round `_round_read` found, if it is `org`'s (any, if None: the operator's command
    line); a `NoRound` otherwise."""
    if not rows or (org is not None and rows[0]["org"] != org):
        raise NoRound(NO_ROUND)
    return dict(rows[0])


def _created_read(round_id: str) -> Read:
    """What a round's making chained (`written.round_created`), its payload."""
    return Read(
        "SELECT payload FROM audit_events WHERE decision_id = ? AND event = ? ORDER BY seq LIMIT 1",
        (f"written:{round_id}", "written.round_created"),
    )


def _payload_of(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The payload `_created_read` found; empty when nothing was chained."""
    payload = json.loads(rows[0]["payload"]) if rows else None
    return payload if isinstance(payload, dict) else {}


class WrittenStore:
    """Grading rounds over an `AuditStore`: its database, its chain and its PHI policy."""

    def __init__(self, store: AuditStore):
        self.store = store

    # -- the operator's -------------------------------------------------------------------------

    def create_round(
        self,
        org: str,
        agent: Agent,
        rubric_name: str,
        run: written.WrittenRun,
        *,
        sample: int,
        seed: int = 0,
        created_by: str,
    ) -> dict[str, Any]:
        """A new open round of `org` from one run of `agent` on its rubric: `sample` of the run's
        outputs, drawn with `seed` and kept in the run's order, each with its context; the
        run's ledger whole. `seed` is the round's from then on, chained with its making: its
        assignments' draws and its report's bootstrap use it, so neither is chosen later. The
        run's remote calls go to the organization's usage ledger. Refused: PHI mode `hash`; a
        run of another agent or another wording of the rubric, or on floors laxer than the
        agent's rubric sets (`written.floors_of`); a sample of no item, or of more than the run
        has (or than `MAX_ITEMS`). Returns ids and counts."""
        try:
            org = accounts.check_org_id(org)
        except ValueError as error:
            raise MendariError(str(error)) from None
        phi = self.store.phi
        if phi.mode == "hash":
            raise MendariError(
                "PHI mode hash keeps no patient text: a round keeps the texts to grade; switch "
                "to encrypt"
            )
        if phi.mode == "off":
            self.store.refuse_plaintext()
        if rubric_name not in agent.manifest.rubrics:
            raise MendariError(f"{agent.id} has no rubric {rubric_name!r}")
        if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
            raise MendariError("the seed is a whole number, 0 or more")
        header = {**rubric_header(agent, rubric_name), "seed": seed}
        said = run.ledger.header
        if said["agent"].get("digest") != agent.digest or said["rubric"].get("name") != rubric_name:
            raise MendariError("the run is of another agent or rubric than the round's")
        if said["rubric"].get("sha256") != header["rubric_sha256"]:
            raise MendariError("the run was made under another wording of the rubric")
        laxer = written.laxer_floors(
            said.get("floors"), written.floors_of(agent.manifest, rubric_name)
        )
        if laxer:
            raise MendariError(
                f"the run's floors are laxer than the agent's rubric sets ({', '.join(laxer)})"
            )
        if isinstance(sample, bool) or not isinstance(sample, int) or sample < 1:
            raise MendariError("a round samples 1 output or more")
        if sample > len(run.items):
            raise MendariError(
                f"the run has {len(run.items)} outputs: a round samples at most that many"
            )
        if sample > MAX_ITEMS:
            raise MendariError(f"a round keeps at most {MAX_ITEMS:,} outputs to grade")
        known = {case["i"] for case in run.ledger.cases if case["i"] is not None}
        if any(item.item not in known for item in run.items):
            raise MendariError("the run's outputs are not those of its ledger")
        ranked = sorted(run.items, key=lambda item: _ranked(seed, item.item))
        drawn = {item.item for item in ranked[:sample]}
        chosen = [item for item in run.items if item.item in drawn]  # the run's order
        if any(_bytes(_canonical(item.context)) > MAX_CONTEXT_BYTES for item in chosen):
            raise MendariError(
                f"an output's context is past {MAX_CONTEXT_BYTES:,} bytes (as JSON): a round "
                "keeps what a grader reads beside a text, and no more"
            )
        round_id, now = str(ids.uuid4()), _now()
        ledger = run.ledger.dumps().decode("utf-8")
        sealing = phi.mode == "encrypt"
        rows = []
        for item in chosen:
            row_id = str(ids.uuid4())
            body = {"written": item.text, "context": item.context}
            kept = phi.seal("written", body, row_id) if sealing else _canonical(body)
            rows.append((row_id, round_id, org, item.item, kept, int(sealing), now))
        made = (round_id, org, agent.id, agent.digest, rubric_name, header["rubric_sha256"],
                _canonical(header), ledger, OPEN, created_by, now)  # fmt: skip
        size = sum(_bytes(row[4]) for row in rows) + _bytes(ledger) + _bytes(made[6])
        if size > MAX_ROUND_BYTES:
            raise MendariError(
                f"a round keeps at most {MAX_ROUND_BYTES // (1024 * 1024)} MiB of texts, contexts "
                f"and ledger, and this one would keep {size:,} bytes: sample fewer outputs"
            )
        # What may keep its texts (a protected database under `off`, a retired key under
        # `encrypt`) in the opening; the round, its items, its usage and its event in one write
        # sent with its COMMIT (ADR-0038), bounded by `MAX_ROUND_BYTES`.
        with self.store._db.session(exclusive=True, reads=self.store._note_reads()) as db:
            self.store._sealing_refused(db.found)
            writes: list[Write] = [
                Insert(
                    "written_rounds",
                    ("id", "org", "agent_id", "agent_digest", "rubric", "rubric_sha256",
                     "header", "ledger", "state", "created_by", "created_at"),
                    (made,),
                ),
                Insert(
                    "written_items",
                    ("id", "round_id", "org", "item", "body", "sealed", "created_at"),
                    tuple(rows),
                ),
            ]  # fmt: skip
            usage = usage_insert(org, "evaluation", run.usage)
            if usage is not None:
                writes.append(usage)
            payload = {
                "round": round_id,
                "agent_id": agent.id,
                "agent_digest": agent.digest,
                "rubric": rubric_name,
                "rubric_sha256": header["rubric_sha256"],
                "ledger": run.ledger.id,
                "items": len(rows),
                "seed": seed,
            }
            chained = self.store._bound(payload, org)
            self.store._append(db, f"written:{round_id}", "written.round_created", chained)
            db.commit_with(writes, "")
        return {
            "round": round_id,
            "items": len(rows),
            "ledger": run.ledger.id,
            "state": OPEN,
            "seed": seed,
        }

    def assign(
        self,
        round_id: str,
        graders: Sequence[str],
        *,
        double: float = DOUBLE,
        org: str | None = None,
    ) -> dict[str, Any]:
        """Give an open round's items to `graders` (user ids): one grader an item, and
        `ceil(double x items)` seeded items a second, different one. Loads are balanced, ties by
        a seeded rank; the seed is the round's own (`create_round`). Each grader holds the
        `labeller` role on a membership in force in the round's organization and no role that
        administers it; a second grader needs two graders. Open assignments whose membership
        no longer holds are withdrawn first, and their items given again. An item that already
        has its graders gets none. Returns ids and counts, never which items are graded twice."""
        if isinstance(double, bool) or not isinstance(double, int | float):
            raise MendariError("`double` is a share, 0 to 1")
        if not (math.isfinite(double) and 0.0 <= double <= 1.0):
            raise MendariError("`double` is a share, 0 to 1")
        users = user_ids(graders, at_least=2 if double > 0 else 1)
        if not _is_uuid(round_id):
            raise NoRound(NO_ROUND)
        withdrawn, made = 0, list[tuple[str, str, str]]()
        # In parts of `ASSIGN_PART` assignments, each its own session: a part's opening reads
        # the round as the parts before it left it, and the draws give the same assignments as
        # one session would (each part continues the same seeded order and loads).
        while True:
            more, ended, part = self._assign_part(round_id, users, double, org)
            withdrawn, made = withdrawn + ended, made + part
            if not more:
                break
        given = Counter(grader for _, _, grader in made)
        return {
            "round": round_id,
            "assigned": len(made),
            "withdrawn": withdrawn,
            "graders": {user: given[user] for user in users},
        }

    def _assign_part(
        self, round_id: str, users: Sequence[str], double: float, org: str | None
    ) -> tuple[bool, int, list[tuple[str, str, str]]]:
        """One session of `assign`: whether more remain to assign after it, how many open
        assignments it withdrew, and what it assigned (assignment id, item row id, grader)."""
        marks = ", ".join("?" for _ in users)
        reads = [
            _round_read(round_id),
            _created_read(round_id),
            # Its open assignments, each with its grader's membership in force: one whose
            # membership no longer holds is withdrawn.
            Read(
                "SELECT a.id, a.membership_id, m.id AS held, m.roles FROM written_assignments a "
                "JOIN written_rounds r ON r.id = a.round_id LEFT JOIN memberships m "
                "ON m.org = r.org AND m.user_id = a.user_id AND m.removed_at IS NULL "
                "WHERE a.round_id = ? AND a.ended_at IS NULL AND a.grades IS NULL ORDER BY a.id",
                (round_id,),
            ),
            Read(
                "SELECT user_id, id, roles FROM memberships WHERE org = (SELECT org FROM "
                f"written_rounds WHERE id = ?) AND user_id IN ({marks}) AND removed_at IS NULL",
                (round_id, *users),
            ),
            Read(
                "SELECT id, item FROM written_items WHERE round_id = ? AND body IS NOT NULL "
                "ORDER BY id",
                (round_id,),
            ),
            Read(
                "SELECT id, item_id, user_id FROM written_assignments WHERE round_id = ? "
                "AND (ended_at IS NULL OR grades IS NOT NULL)",
                (round_id,),
            ),
        ]
        # The round, its open assignments, its graders' memberships and its items, in the
        # opening; the withdrawn assignments ended, a part's new ones and their events in one
        # write sent with its COMMIT (ADR-0038).
        with self.store._db.session(exclusive=True, reads=reads) as db:
            rounds, created, open_rows, members, items, held = db.found
            found = _round_of(rounds, org)
            if found["state"] != OPEN:
                raise MendariError(f"round {round_id} is {found['state']}: nothing is assigned")
            owner = str(found["org"])
            seed = _seed_of(_payload_of(created))
            stale = [
                str(row["id"])
                for row in open_rows
                if (
                    _labeller(
                        None if row["held"] is None else {"id": row["held"], "roles": row["roles"]}
                    )
                    is None
                )
                or str(row["held"]) != row["membership_id"]
            ]
            by_user = {str(row["user_id"]): row for row in members}
            memberships = {user: _labeller_id(by_user.get(user), owner, user) for user in users}
            holders: dict[str, list[str]] = {str(row["id"]): [] for row in items}
            loads: Counter[str] = Counter({user: 0 for user in users})
            withdrawn = set(stale)
            for row in held:
                if str(row["id"]) in withdrawn:
                    continue
                if str(row["item_id"]) in holders:
                    holders[str(row["item_id"])].append(str(row["user_id"]))
                if str(row["user_id"]) in loads:
                    loads[str(row["user_id"])] += 1
            hashes = {str(row["id"]): str(row["item"]) for row in items}
            ranked = sorted(holders, key=lambda row_id: _ranked(seed, "double", hashes[row_id]))
            twice = set(ranked[: math.ceil(double * len(ranked))])
            now = _now()
            planned: list[tuple[str, str]] = []  # (item row id, grader)
            for row_id in sorted(
                holders, key=lambda row_id: _ranked(seed, "order", hashes[row_id])
            ):
                wanted = 2 if row_id in twice else 1
                while len(holders[row_id]) < wanted:
                    free = [user for user in users if user not in holders[row_id]]
                    if not free:
                        break
                    grader = min(
                        free,
                        key=lambda user: (loads[user], _ranked(seed, hashes[row_id], user)),
                    )
                    planned.append((row_id, grader))
                    holders[row_id].append(grader)
                    loads[grader] += 1
            made = [(str(ids.uuid4()), row_id, grader) for row_id, grader in planned[:ASSIGN_PART]]
            writes: list[Write] = []
            if stale:
                writes.append(
                    Update(
                        "written_assignments",
                        ("id",),
                        ("ended_at",),
                        tuple((assignment, now) for assignment in stale),
                    )
                )
            if made:
                writes.append(
                    Insert(
                        "written_assignments",
                        ("id", "org", "round_id", "item_id", "user_id", "membership_id",
                         "created_at"),
                        tuple(
                            (assignment, owner, round_id, row_id, grader, memberships[grader],
                             now)
                            for assignment, row_id, grader in made
                        ),
                    )
                )  # fmt: skip
            entries = [
                (
                    f"written:{round_id}",
                    self.store._bound(
                        {
                            "round": round_id,
                            "item": hashes[row_id],
                            "assignment": assignment,
                            "grader": grader,
                        },
                        owner,
                    ),
                )
                for assignment, row_id, grader in made
            ]
            self.store._append_many(db, "written.assigned", entries)
            if writes:
                db.commit_with(writes, "")
        return len(planned) > ASSIGN_PART, len(stale), made

    def _round(self, db: Session, round_id: str, org: str | None) -> dict[str, Any]:
        """A round's row, if it is `org`'s (any, if None: the operator's command line)."""
        rows = []
        if _is_uuid(round_id):
            rows = db.all("SELECT * FROM written_rounds WHERE id = ?", (round_id,))
        return _round_of(rows, org)

    def close(
        self,
        round_id: str,
        *,
        by: str,
        org: str | None = None,
        resamples: int = stats.RESAMPLES,
        restoring: bool = False,
        taken: Recorded | None = None,
    ) -> dict[str, Any]:
        """Close an open round: end its open assignments, compute the report
        (`evals/written.py` `report`) from the round's ledger and the grades given (each
        grader named by user id), store it, and erase every text the round still keeps. Chained
        (`written.round_closed`: how many grades, how many texts erased, the report's hash, who
        closed it). A round already closed is refused. Three steps, so the chain's lock is not
        held while the report is computed: the round is `closing` between the first and the
        last, which takes no assignment and no grade; a `closing` round is closed by running
        this again. Returns the stored report.

        Everything the report is decided on is checked before the first step, which cannot be
        undone, so the report is never refused after it: fewer than `stats.RESAMPLES`
        resamples is refused (a state is never decided on a handful of draws), and so is a `by`
        that names no one. So is what the round stores, against what its making and its grades
        chained: a stored ledger that is not the one `written.round_created` chained, does not
        read as one, or holds floors laxer than the engine's; a rubric that is not the one
        chained and the ledger's; grades that are not the ones chained, or not of the ledger's
        criteria and levels (`written.ledger_grades_problem`). A refused close changes nothing:
        the round stays as it was (open, or `closing` when an earlier close was interrupted),
        to be closed once what it stores is restored. The floors are held to the engine's, not
        to the agent's rubric (`create_round` did that, and closing has no manifest): a ledger
        and the id its making chained both rewritten pass on floors between the two, and break
        `audit verify`. The bootstrap's seed is the round's own, chained when it was made:
        closing takes none. `restoring` is `close_again`'s alone: the name it closes under is
        refused a person. With a recovery journal the close is recorded there first (`taken`, what
        it took: this calls itself with it)."""
        problem = written.resamples_problem(resamples)
        if problem is not None:
            raise MendariError(problem)
        if not isinstance(by, str) or not by.strip():
            raise MendariError("closing a round names who closes it")
        if (by.strip() == RESTORE_ID) is not restoring:
            raise MendariError(f"{RESTORE_ID} is Mendari's own name for a round closed again")
        if not _is_uuid(round_id):
            raise NoRound(NO_ROUND)
        if taken is None:

            def asked(db: Session) -> list[Asked]:
                if self._round(db, round_id, org)["state"] == CLOSED:
                    raise MendariError(f"round {round_id} is already closed")
                return [(CLOSING_A_ROUND, [("round", round_id)])]

            with self.store.recording(asked) as taken:
                return self.close(
                    round_id, by=by, org=org, resamples=resamples, restoring=restoring, taken=taken
                )
        decision = f"written:{round_id}"
        reads = [
            _round_read(round_id),
            _created_read(round_id),
            Read(
                "SELECT seq, event, payload FROM audit_events WHERE decision_id = ? AND event = ? "
                "ORDER BY seq",
                (decision, "written.graded"),
            ),
            Read(
                "SELECT id, round_id, item_id, user_id, grades, ended_at FROM written_assignments "
                "WHERE round_id = ? ORDER BY id",
                (round_id,),
            ),
            Read("SELECT id, item FROM written_items WHERE round_id = ?", (round_id,)),
            Read(
                "SELECT a.user_id, a.grades, i.item FROM written_assignments a "
                "JOIN written_items i ON i.id = a.item_id WHERE a.round_id = ? "
                "AND a.grades IS NOT NULL ORDER BY a.created_at, a.id",
                (round_id,),
            ),
        ]
        # The round, what its making and its grades chained, its assignments and its items, in
        # the opening; its open assignments ended and the round `closing` in one write sent
        # with its COMMIT (ADR-0038).
        with self.store._db.session(exclusive=True, reads=[*reads, *taken.reads]) as db:
            taken.opened(db.found)
            rounds, made, graded_events, assignment_rows, item_rows, graded = db.found[:6]
            found = _round_of(rounds, org)
            if found["state"] == CLOSED:
                raise MendariError(f"round {round_id} is already closed")
            owner = str(found["org"])
            created = _payload_of(made)
            seed = _seed_of(created)
            # Everything the report is decided on is checked here, before the first change,
            # which cannot be undone: a close refused past it would leave the round `closing`,
            # refused alike on every try. So `report` below refuses nothing.
            #
            # The ledger: its floors and the judge's grades decide the report, whose hash is then
            # chained, so a ledger edited in the database (floors lowered, grades changed) would
            # be served as the round's own. It is the one the round's making chained (`verify`
            # holds it to that too), it reads as a ledger, and its floors are never laxer than
            # the engine's, which no manifest lowers (`create_round` held them to the agent's).
            if created.get("ledger") != ledger_id(str(found["ledger"])):
                raise MendariError(
                    f"round {round_id} is not closed: its stored ledger is not the one its "
                    "making recorded in the audit trail"
                )
            ledger = written.WrittenLedger.loads(
                str(found["ledger"]).encode("utf-8"), where=f"round {round_id}"
            )
            laxer = written.laxer_floors(ledger.header["floors"], written.ENGINE_FLOORS)
            if laxer:
                raise MendariError(
                    f"round {round_id} is not closed: its ledger's floors are laxer than the "
                    f"engine's ({', '.join(laxer)})"
                )
            # The rubric the grades are bound to: the round's, as its making chained it and as
            # its ledger names it.
            rubric_sha256 = str(found["rubric_sha256"])
            said = (created.get("rubric_sha256"), ledger.header["rubric"]["sha256"])
            if said != (rubric_sha256, rubric_sha256):
                raise MendariError(
                    f"round {round_id} is not closed: its rubric is not the one its making "
                    "recorded in the audit trail"
                )
            # The grades: the report is built from the rows' grades and its hash then chained, so
            # a report of grades edited in the database would be served as the round's own. They
            # are the ones their events chained, as `verify` checks them (`check_stored`, the
            # round's rows only: a grade changed, moved, given to another grader, or stored with
            # no event), and each is of the ledger's criteria and levels (a grade is recorded
            # against the round's `header`, which nothing chains).
            broken, _ = check_stored(
                graded_events,
                {},
                {str(row["id"]): row for row in assignment_rows},
                {str(row["id"]): str(row["item"]) for row in item_rows},
            )
            if broken is not None:
                raise MendariError(
                    f"round {round_id} is not closed: its stored grades are not the ones the audit "
                    "trail holds (run `mendari audit verify`)"
                )
            grades = written.Grades(
                rubric_sha256,
                tuple(
                    written.Grade(
                        str(row["item"]), str(row["user_id"]), json.loads(row["grades"])["values"]
                    )
                    for row in graded
                ),
            )
            problem = written.ledger_grades_problem(ledger, grades)
            if problem is not None:
                raise MendariError(f"round {round_id} is not closed: {problem}")
            now = _now()
            ending = tuple((row["id"], now) for row in assignment_rows if row["ended_at"] is None)
            writes: list[Write] = []
            if ending:
                writes.append(Update("written_assignments", ("id",), ("ended_at",), ending))
            writes.append(Update("written_rounds", ("id",), ("state",), ((round_id, CLOSING),)))
            db.commit_with(writes, "")
        report = written.run_report(
            written.report(ledger, grades, seed=seed, resamples=resamples), ledger
        )
        stored = _canonical(report)
        kept = Read(
            "SELECT id FROM written_items WHERE round_id = ? AND body IS NOT NULL ORDER BY id",
            (round_id,),
        )
        # The round and the items it still keeps, in the opening; its texts erased, the round
        # closed with its report and its event in one write sent with its COMMIT (ADR-0038).
        closing = [_round_read(round_id), kept, *taken.reads]
        with self.store._db.session(exclusive=True, reads=closing) as db:
            taken.opened(db.found)
            rounds, erasing = db.found[:2]
            again = _round_of(rounds, org)
            if again["state"] != CLOSING:
                raise MendariError(f"round {round_id} is {again['state']}: it was closed meanwhile")
            now = _now()
            erased = [str(row["id"]) for row in erasing]
            payload = {
                "round": round_id,
                "graded": len(graded),
                "erased": len(erased),
                "report_sha256": report["result_sha256"],
                "by": by,
            }
            chained = self.store._bound(payload, owner)
            taken.chained(
                self.store._append_many(db, "written.round_closed", [(decision, chained)])
            )
            writes = []
            if erased:
                writes.append(
                    Update(
                        "written_items",
                        ("id",),
                        ("body", "erased_at"),
                        tuple((item, None, now) for item in erased),
                    )
                )
            writes.append(
                Update(
                    "written_rounds",
                    ("id",),
                    ("state", "closed_at", "report"),
                    ((round_id, CLOSED, now, stored),),
                )
            )
            db.commit_with(writes, "")
        if erased:
            self.store.truncate_wal(wait=False)  # never waits: see `AuditStore.truncate_wal`
        return {
            "round": round_id,
            "state": CLOSED,
            "graded": len(graded),
            "erased": len(erased),
            "report": report,
        }

    def close_again(
        self, round_id: str, *, recorded: bool = False
    ) -> Literal["closed", "done", "withheld"]:
        """Close a round whose close a restore undid (ADR-0042, the owner's decision 10), under
        `RESTORE_ID`: its report is over the grades this store holds, so it can differ from the
        one lost. `done`: it was closed already. A close refused by the round's own rules leaves
        this round alone `withheld`: in the state `closing`, in which no grader is shown a text,
        until a person closes it or retention erases what it keeps. `recorded`: as
        `AuditStore.erase_again`'s."""
        try:
            self.close(
                round_id, by=RESTORE_ID, restoring=True, taken=Recorded() if recorded else None
            )
        except Unavailable:
            raise
        except MendariError:
            marked = Read("SELECT name FROM settings WHERE name = ?", (WITHHELD + round_id,))
            reads = [_round_read(round_id), marked]
            with self.store._db.session(exclusive=True, reads=reads) as db:
                found = _round_of(db.found[0], None)
                if found["state"] == CLOSED:
                    return "done"
                writes: list[Write] = [
                    Update("written_rounds", ("id",), ("state",), ((round_id, CLOSING),))
                ]
                if not db.found[1]:
                    mark = ((WITHHELD + round_id, _now()),)
                    writes.append(Insert("settings", ("name", "value"), mark))
                db.commit_with(writes, "")
            return "withheld"
        return "closed"

    # -- reads: ids and counts ---------------------------------------------------------------------

    def progress(self, round_id: str, *, org: str | None = None) -> dict[str, Any]:
        """A round's labelling so far: its state, its items (and how many texts are erased), its
        assignments by state, and each grader's by user id. An ungraded assignment whose
        draft was erased is withdrawn from grading even if the round is still open. Counts
        only: no grade, and never which items have two graders."""
        with self.store._db.snapshot() as db:
            found = self._round(db, round_id, org)
            items = db.all(
                "SELECT id, body IS NOT NULL AS kept FROM written_items WHERE round_id = ?",
                (round_id,),
            )
            rows = db.all(
                "SELECT item_id, user_id, ended_at, grades FROM written_assignments "
                "WHERE round_id = ?",
                (round_id,),
            )
        graders: dict[str, dict[str, int]] = {}
        graded_items: Counter[str] = Counter()
        kept = {item["id"] for item in items if item["kept"]}
        for row in rows:
            own = graders.setdefault(str(row["user_id"]), {"graded": 0, "open": 0, "withdrawn": 0})
            if row["grades"] is not None:
                own["graded"] += 1
                graded_items[str(row["item_id"])] += 1
            elif row["ended_at"] is None and row["item_id"] in kept:
                own["open"] += 1
            else:
                own["withdrawn"] += 1
        return {
            "round": round_id,
            "state": str(found["state"]),
            "note": CLOSING_NOTE if found["state"] == CLOSING else None,
            "items": len(items),
            "erased": len(items) - len(kept),
            "items_graded": len(graded_items),
            "assignments": {
                state: sum(own[state] for own in graders.values())
                for state in ("graded", "open", "withdrawn")
            },
            "graders": dict(sorted(graders.items())),
        }

    def rounds(self, org: str | None, agent_id: str | None = None) -> list[dict[str, Any]]:
        """`org`'s rounds (every organization's, if None: the command line), oldest first,
        optionally one agent's: ids, the rubric and its hash, the state, times, counts and,
        once closed, the stored report. Never a text, a context or a single grade.

        A closed round's report is served only while it is the one the round's closing chained:
        its hash is recomputed from the stored report and compared with the
        `written.round_closed` event's. One that differs (edited in the database) is not
        served: `report` is null and `note` says why. A round left `closing` says so in `note`
        too, with how to finish it."""
        with self.store._db.session(exclusive=False) as db:
            where, params = [], []
            if org is not None:
                where.append("r.org = ?")
                params.append(org)
            if agent_id is not None:
                where.append("r.agent_id = ?")
                params.append(agent_id)
            rows = db.all(
                "SELECT r.id, r.org, r.agent_id, r.agent_digest, r.rubric, r.rubric_sha256, "
                "r.state, r.created_by, r.created_at, r.closed_at, r.report, "
                "(SELECT count(*) FROM written_items i WHERE i.round_id = r.id) AS items, "
                "(SELECT count(*) FROM written_assignments a WHERE a.round_id = r.id "
                "AND a.grades IS NOT NULL) AS graded, "
                "(SELECT count(*) FROM written_assignments a JOIN written_items i "
                "ON i.id = a.item_id AND i.round_id = a.round_id WHERE a.round_id = r.id "
                "AND a.grades IS NULL AND a.ended_at IS NULL AND i.body IS NOT NULL) AS waiting "
                "FROM written_rounds r"
                + (f" WHERE {' AND '.join(where)}" if where else "")
                + " ORDER BY r.created_at, r.id",
                params,
            )
            chained = {
                str(row["decision_id"]).removeprefix("written:"): json.loads(row["payload"]).get(
                    "report_sha256"
                )
                for row in db.all(
                    "SELECT decision_id, payload FROM audit_events WHERE event = ? ORDER BY seq",
                    ("written.round_closed",),
                )
            }
        listed = []
        for row in rows:
            report = None if row["report"] is None else json.loads(row["report"])
            note = CLOSING_NOTE if row["state"] == CLOSING else None
            if report is not None and report_hash(report) != chained.get(str(row["id"])):
                report, note = None, REPORT_MISMATCH
            listed.append((row, report, note))
        return [
            {
                "id": str(row["id"]),
                "org": str(row["org"]),
                "agent_id": str(row["agent_id"]),
                "agent_digest": str(row["agent_digest"]),
                "rubric": str(row["rubric"]),
                "rubric_sha256": str(row["rubric_sha256"]),
                "state": str(row["state"]),
                "created_by": str(row["created_by"]),
                "created_at": str(row["created_at"]),
                "closed_at": row["closed_at"],
                "items": int(row["items"]),
                "graded": int(row["graded"]),
                "open": int(row["waiting"]),
                "note": note,
                "report": report,
            }
            for row, report, note in listed
        ]

    # -- a grader's -------------------------------------------------------------------------------

    def next_item(self, user_id: str, *, org: str) -> dict[str, Any] | None:
        """What a grader grades next: their oldest open assignment in an open round of `org`,
        the organization they act for, while the membership it was made on is in force as a
        labeller's. The item's text and context are opened, and `written.item_read` is chained
        in the same transaction, before anything is returned: the assignment's id, each
        criterion's levels (`questions`), the rubric's words for each (`guidance`), the written
        text with what it is, and the context (`input`). Never a judge's grade, another
        grader's, or the agent's answers. None: nothing waits for them."""
        if not (isinstance(user_id, str) and accounts.USER_ID.fullmatch(user_id)):
            return None
        reads = [
            Read(_MEMBERSHIP, (org, user_id)),
            Read(
                "SELECT a.id, a.round_id, i.id AS item_row, i.item, i.body, i.sealed, r.header "
                "FROM written_assignments a JOIN written_rounds r ON r.id = a.round_id "
                "JOIN written_items i ON i.id = a.item_id "
                f"WHERE a.user_id = ? AND a.org = ? AND a.membership_id = ({_MEMBERSHIP_ID}) "
                "AND a.ended_at IS NULL AND a.grades IS NULL AND r.state = ? AND r.org = a.org "
                "AND i.body IS NOT NULL ORDER BY a.created_at, a.id LIMIT 1",
                (user_id, org, org, user_id, OPEN),
            ),
        ]
        # The grader's membership and their next item, in the opening; the item's showing
        # chained, its one write sent with the session's COMMIT (ADR-0038).
        with self.store._db.session(exclusive=True, reads=reads) as db:
            members, rows = db.found
            if _labeller(members[0] if members else None) is None or not rows:
                return None
            row = rows[0]
            header = json.loads(row["header"])
            if int(row["sealed"]):
                body, _ = self.store.phi.open("written", str(row["body"]), str(row["item_row"]))
            else:
                body = json.loads(row["body"])
            payload = {
                "round": str(row["round_id"]),
                "item": str(row["item"]),
                "assignment": str(row["id"]),
                "grader": user_id,
            }
            chained = self.store._bound(payload, org)
            self.store._append(db, f"written:{row['round_id']}", "written.item_read", chained)
        criteria = header["criteria"]
        return {
            "assignment": str(row["id"]),
            "questions": {key: [level for level, _ in c["levels"]] for key, c in criteria.items()},
            "guidance": {
                key: {
                    "instructions": c["instructions"],
                    "display": c.get("display"),
                    "levels": {level: anchor for level, anchor in c["levels"]},
                }
                for key, c in criteria.items()
            },
            "written": {
                "name": header["output"]["name"],
                "description": header["output"]["description"],
                "text": body["written"],
            },
            "input": body["context"],
        }

    def record_grades(
        self, assignment_id: str, user_id: str, values: Mapping[str, Any], *, org: str
    ) -> dict[str, Any]:
        """A grader's grades of one assignment, for `org`, the organization they act for. Refused
        with one message (`NoAssignment`) whether the assignment is unknown, another grader's,
        another organization's, closed (graded or withdrawn), missing its draft, in a round
        no longer open, or on a membership no longer in force as a labeller's. Every criterion
        must be graded with one of its levels. A `LabelError` names the criterion, never the
        value. The one submission per assignment is kept with a 32-byte salt and its commitment
        is chained in `written.graded`. The answer gives the count of items still waiting for
        the grader."""
        if not (
            _is_uuid(assignment_id)
            and isinstance(user_id, str)
            and accounts.USER_ID.fullmatch(user_id)
        ):
            raise NoAssignment(NO_ASSIGNMENT)
        claim = self.store.keyed("grade")
        reads = [
            Read(
                "SELECT a.id, a.org, a.round_id, a.user_id, a.membership_id, a.ended_at, "
                "a.grades, r.state, r.header, i.item, i.body IS NOT NULL AS kept "
                "FROM written_assignments a JOIN written_rounds r ON r.id = a.round_id "
                "JOIN written_items i ON i.id = a.item_id WHERE a.id = ?",
                (assignment_id,),
            ),
            Read(_MEMBERSHIP, (org, user_id)),
            # What waits for the grader, this assignment included when its text is kept.
            self.store.key_lookup(
                claim,
                Read(
                    "SELECT count(*) AS n FROM written_assignments a "
                    "JOIN written_rounds r ON r.id = a.round_id "
                    "JOIN written_items i ON i.id = a.item_id WHERE a.user_id = ? AND a.org = ? "
                    f"AND a.membership_id = ({_MEMBERSHIP_ID}) AND a.ended_at IS NULL "
                    "AND a.grades IS NULL AND r.state = ? AND i.body IS NOT NULL",
                    (user_id, org, org, user_id, OPEN),
                ),
            ),
        ]
        # The assignment, the grader's membership and what waits for them, in the opening; the
        # grade and its event in one write sent with its COMMIT (ADR-0038).
        with self.store._db.session(exclusive=True, reads=reads) as db:
            assignments, members, waiting = db.found
            if claim is not None:
                claim.check_opening(waiting[0])
            row = assignments[0] if assignments else None
            if (
                row is None
                or row["user_id"] != user_id
                or row["org"] != org
                or row["ended_at"] is not None
                or row["grades"] is not None
                # A previously displayed draft may have been purged while this round stayed
                # open. Check its presence inside the same exclusive session as the grade.
                or not row["kept"]
                or row["state"] != OPEN
            ):
                raise NoAssignment(NO_ASSIGNMENT)
            membership = _labeller(members[0] if members else None)
            if membership is None or str(membership["id"]) != row["membership_id"]:
                raise NoAssignment(NO_ASSIGNMENT)
            criteria = json.loads(row["header"])["criteria"]
            questions = {key: [level for level, _ in c["levels"]] for key, c in criteria.items()}
            problem = _grades_problem(values, questions)
            if problem is not None:
                raise LabelError(problem)
            given = {key: values[key] for key in questions}
            round_id, item = str(row["round_id"]), str(row["item"])
            salt = ids.token_bytes(SALT_BYTES)
            now = _now()
            kept = _canonical({"salt": base64.b64encode(salt).decode(), "values": given})
            payload = {
                "round": round_id,
                "item": item,
                "assignment": assignment_id,
                "grader": user_id,
                "grade_ref": {
                    "id": assignment_id,
                    "sha256": grade_ref(salt, round_id, item, assignment_id, given),
                },
            }
            chained = self.store._bound(payload, org)
            (event,) = self.store._append_many(
                db, "written.graded", [(f"written:{round_id}", chained)]
            )
            remaining = int(waiting[0]["n"]) - 1
            if claim is not None:
                # The sole response field is a count at this instant. It cannot be
                # inferred from a later assignment queue. Its lifetime is the key's.
                claim.committed_kind = f"grade/1/{remaining}"
            graded = Update(
                "written_assignments",
                ("id",),
                ("grades", "graded_at", "ended_at"),
                ((assignment_id, kept, now, now),),
            )
            self.store.commit_event(db, claim, event, [graded])
        return {"remaining": remaining}

    def replay_grade(self, row: KeyRow) -> Replay | None:
        """Recheck the same membership, returning only the original queue count.

        A later membership of the same person is a separate grant. Never read
        an item's text, the submitted levels, the grader's salt or a report.
        """
        count = row.result_kind.removeprefix("grade/1/")
        if not (
            row.result_kind.startswith("grade/1/")
            and 1 <= len(count) <= 19
            and count.isascii()
            and count.isdecimal()
            and str(int(count)) == count
            and int(count) < 2**63
        ):
            return None
        event = self.store.replay_event(row.ids, "written.graded", row.org, administrative=True)
        if event is None:
            return None
        payload = event["payload"]
        if (
            payload.get("grader") != row.principal
            or row.ids[0] != f"written:{payload.get('round')}"
        ):
            return None
        with self.store._db.snapshot() as db:
            membership = labeller_membership(db, row.org, row.principal)
            if membership is None or not db.one(
                "SELECT 1 AS present FROM written_assignments WHERE id = ? AND org = ? "
                "AND user_id = ? AND membership_id = ? AND round_id = ? AND grades IS NOT NULL",
                (payload["assignment"], row.org, row.principal, membership["id"], payload["round"]),
            ):
                return None
        return Replay({"remaining": int(count)})

    def labelling(self, user_id: str, *, org: str) -> dict[str, Any]:
        """A grader's own work in `org`, round by round, oldest first: how many of their items
        wait there (`open`: as `next_item` serves them) and how many they graded (`labelled`);
        and how many wait in all (`remaining`). The shape blind labelling answers with, a round
        where it has a set, so one screen shows both. Ids and counts only: nothing is opened,
        so nothing is chained."""
        if not (isinstance(user_id, str) and accounts.USER_ID.fullmatch(user_id)):
            return {"sets": [], "remaining": 0}
        with self.store._db.session(exclusive=False) as db:
            membership = labeller_membership(db, org, user_id)
            if membership is None:
                return {"sets": [], "remaining": 0}
            rows = db.all(
                "SELECT a.round_id, a.membership_id, a.ended_at, a.grades, r.state, "
                "i.body IS NOT NULL AS kept FROM written_assignments a "
                "JOIN written_rounds r ON r.id = a.round_id "
                "JOIN written_items i ON i.id = a.item_id "
                "WHERE a.user_id = ? AND a.org = ? AND r.org = a.org ORDER BY a.created_at, a.id",
                (user_id, org),
            )
        counted: dict[str, dict[str, int]] = {}
        for row in rows:
            held = counted.setdefault(str(row["round_id"]), {"open": 0, "labelled": 0})
            if row["grades"] is not None:
                held["labelled"] += 1
            elif (
                row["ended_at"] is None
                and row["state"] == OPEN
                and row["kept"]
                and str(row["membership_id"]) == str(membership["id"])
            ):
                held["open"] += 1
        sets = [{"set": key, **held} for key, held in counted.items() if any(held.values())]
        return {"sets": sets, "remaining": sum(held["open"] for held in sets)}

    def assignment_round(self, assignment_id: str, user_id: str, *, org: str) -> str | None:
        """The round of one of `user_id`'s own assignments in `org`, open or graded: what the
        security log names of a grader's work (round ids only). None for an id that is unknown,
        another grader's or another organization's."""
        if not _is_uuid(assignment_id):
            return None
        with self.store._db.session(exclusive=False) as db:
            row = db.one(
                "SELECT round_id FROM written_assignments WHERE id = ? AND user_id = ? AND org = ?",
                (assignment_id, user_id, org),
            )
        return None if row is None else str(row["round_id"])
