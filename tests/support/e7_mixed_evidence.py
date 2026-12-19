# SPDX-License-Identifier: Apache-2.0
"""Private witnesses for the small, serial E7 copy. Nothing here is a report."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass

from starlette.testclient import httpx

from mendari import Agent, AuditStore, log_format
from mendari.core import clock, idempotency, replay, replay_wire, tenancy
from mendari.core.audit._base import STORE_ONLY
from mendari.core.canonical import canonical
from mendari.core.db import Session
from mendari.core.log import ENGINE, REGISTRY, Layout
from mendari.core.log.heads import Trusted, verifier_key
from mendari.core.log.receipts import Receipts, receipt_url
from mendari.hub.publications import row_sha
from mendari.server.shared import NOTICE
from tests.support import bench_data_http as http
from tests.support.bench_data import JSON, digest, encoded
from tests.support.bench_data_engine import PRIORITIES
from tests.support.bench_data_fixture import Scenario, _row_digest, count, require
from tests.support.bench_mounted import Copy

DECIDE = log_format.ROUTES[0]
# A 200-event fixture fits in memory. Include the old rows in the final comparison
# so replacing one of them cannot compensate for an unexplained new effect.
_TABLES = {
    "organizations": "id",
    "deployments": "id",
    "decisions": "id",
    "decision_inputs": "decision_id",
    "feedback": "id",
    "automation_holds": "id",
    "hub_sites": "id",
    "idempotency_keys": "key_hash",
    "idempotency_parts": "id",
}
_CHAINS = ("audit_events", "hub_events")
_QUEUE_FIELDS = {
    "input_restricted",
    "input_read",
    "feedback_up",
    "feedback_down",
    "followed_by",
    "actions",
    "outputs",
}


@dataclass(frozen=True, repr=False)
class Person:
    org: str
    actor: str
    principal: str
    headers: dict[str, str]


@dataclass(frozen=True, repr=False)
class Original:
    subject: str
    org: str
    pending: bytes
    answer: bytes
    key: idempotency.KeyRow | None


def _image(store: AuditStore) -> dict[tuple[str, str], str]:
    rows = {}
    with store._db.snapshot() as db:
        for table, field in _TABLES.items():
            for row in db.all(f"SELECT * FROM {table}"):
                key = table, row[field]
                require(key not in rows, "ambiguous mixed row")
                rows[key] = _row_digest(row)
    return rows


def _last(db: Session, table: str) -> tuple[int, str]:
    row = db.one(f"SELECT seq, hash FROM {table} ORDER BY seq DESC LIMIT 1")
    if not row:
        raise ValueError("missing mixed chain")
    return row["seq"], row["hash"]


class Effects:
    """Check each request before admitting the next. A total alone loses attribution."""

    def __init__(self, store: AuditStore, clone: Copy, agent: Agent):
        self.store, self.agent, self.scenario = store, agent, clone.engine
        self.rows = _image(store)
        self.sizes = [clone.fixture[profile]["events"] for profile in ("engine", "registry")]
        with store._db.snapshot() as db:
            self.last = [_last(db, table) for table in _CHAINS]
        self.calls: Counter[str] = Counter()
        self.originals: dict[str, Original] = {}
        self.pending: dict[str, JSON] = {}
        # _ExpectedQueue authenticates the entire ordered stream. Its hot-page cache
        # omits the second and rotating owners, so retain every row of this small cut.
        witness = http._ExpectedQueue(clone.queue, clone.fixture["engine"])
        with clone.queue.open("rb") as source:
            for line in source:
                row = json.loads(line)
                self.pending[row["id"]] = row
        require(len(self.pending) == witness.total, "duplicate mixed queue row")
        self.trusted = _trusted(store, clone.engine, ENGINE)
        self.peer = _trusted(store, clone.registry, REGISTRY)
        self.head = ""

    def quiet(self, store: AuditStore) -> None:
        with store._db.snapshot() as db:
            require(
                self.last == [_last(db, table) for table in _CHAINS],
                "unexpected activity outside a request",
            )

    def take(self, *kinds: str, registry: bool = False) -> list[JSON]:
        """The exact events since the previous boundary, on both chains. No dense seq assumption."""
        found = []
        with self.store._db.snapshot() as db:
            for i, table in enumerate(_CHAINS):
                wanted = kinds if i == int(registry) else ()
                seq, head = self.last[i]
                rows = db.all(
                    f"SELECT * FROM {table} WHERE seq > ? ORDER BY seq LIMIT ?",
                    (seq, len(wanted) + 1),
                )
                require(tuple(e["event"] for e in rows) == wanted, "wrong mixed events")
                for row in rows:
                    require(row["prev_hash"] == head, "mixed history changed")
                    seq, head = row["seq"], row["hash"]
                    row["payload"] = json.loads(row["payload"])
                    found.append(row)
                require(_last(db, table) == (seq, head), "missing mixed tail")
                self.last[i] = seq, head
                self.sizes[i] += len(rows)
        return found

    def _added(self, table: str, identity: str) -> JSON:
        require((table, identity) not in self.rows, "reused mixed effect")
        with self.store._db.snapshot() as db:
            row = db.one(f"SELECT * FROM {table} WHERE {_TABLES[table]} = ?", (identity,))
        if row is None:
            raise ValueError("missing mixed effect")
        self.rows[table, identity] = _row_digest(row)
        return row

    def page(self, org: str) -> list[JSON]:
        return sorted(
            (row for row in self.pending.values() if row["org"] == org),
            key=lambda row: (PRIORITIES.index(row["priority"]), row["at"], row["id"]),
        )[:50]

    def queued(
        self, page: list[JSON], wanted: list[JSON], arguments: dict[tuple[str, str], str]
    ) -> None:
        http._check_page(page, wanted, True)
        for item in page:
            record = item["record"]
            require(
                item["input_read"] is True
                and item["input_restricted"] is False
                and item["review_status"] == "pending"
                and record["input_hash"] == self.store.phi.input_hash(record["input"]),
                "wrong queue disclosure",
            )
            # Undo only the queue's presentation of the committed decision. Neither the
            # response's nested record nor its top-level columns can vouch for the other.
            row = {k: v for k, v in item.items() if k not in _QUEUE_FIELDS}
            row["record"] = self.stored_record(item["id"], {**record, "input": None})
            if row["after_ids"] is not None:
                row["after_ids"] = canonical(row["after_ids"])
            require(_row_digest(row) == self.rows["decisions", item["id"]], "wrong queue decision")
            for action in item.get("actions", []):
                require(
                    self.store.phi.arguments_hash(action["arguments"])
                    == action["arguments_hash"]
                    == arguments[item["id"], action["id"]],
                    "wrong queue arguments",
                )

    def stored_record(self, subject: str, record: JSON) -> str:
        """The row's record, from one the queue served: what only the store reads (`STORE_ONLY`,
        ADR-0040) is never served, and only the row's own bytes give it back. The digest the
        caller compares then vouches for the rest, served, and for those keys, kept."""
        require(not set(STORE_ONLY) & record.keys(), "store-only record keys served")
        with self.store._db.snapshot() as db:
            row = db.one("SELECT record FROM decisions WHERE id = ?", (subject,))
        if row is None:
            raise ValueError("missing mixed effect")
        kept = json.loads(row["record"])
        return canonical({**record, **{key: kept[key] for key in STORE_ONLY}})

    def organization(self, org: str, made: JSON) -> None:
        (event,) = self.take("organization.created")
        require(
            event["decision_id"] == f"org:{org}"
            and event["payload"]["org"] == org
            and self._added("organizations", org) == made,
            "wrong mixed organization",
        )

    def created(
        self, person: Person, inputs: JSON, reply: httpx.Response, key: str | None, *, first: bool
    ) -> Original:
        if first:
            deployment, event = self.take("deployment.recorded", "decision.created")
            require(
                deployment["payload"]["agent_id"] == self.agent.id
                and deployment["payload"]["agent_digest"] == self.agent.digest
                and deployment["payload"]
                == self._added("deployments", deployment["payload"]["id"]),
                "wrong mixed deployment",
            )
        else:
            (event,) = self.take("decision.created")
        subject, payload = event["decision_id"], event["payload"]
        row = self._added("decisions", subject)
        kept = self._added("decision_inputs", subject)
        record = json.loads(row["record"])
        require(
            row["org"] == person.org == payload["org"]
            and payload["requested_by"] == person.actor
            and row["agent_id"] == self.agent.id
            and row["agent_digest"] == self.agent.digest
            and row["agent_version"] == self.agent.version
            and row["outcome"] == record["outcome"] == "HUMAN_REVIEW"
            and row["review_status"] == "pending"
            and row["priority"] == record["priority"] == "routine"
            and row["recommendation"] == record["recommendation"] == "refill"
            and row["refused"] == row["provider_errors"] == 0
            and row["created_at"] == record["created_at"] == clock.utc_iso()
            and record["id"] == subject
            and record["input_hash"] == self.store.phi.input_hash(inputs)
            and record.pop("input") is None
            and self.store.phi.decrypt(subject, kept["ciphertext"]) == inputs
            and digest(row["record"].encode()) == payload["record_sha256"],
            "wrong committed mixed decision",
        )
        # The record is `/2` (ADR-0040): the answer's, but for the store's own `input`, its
        # format and the replay member of the attempt that committed, which must replay to it.
        require(
            record.pop("record_format") == replay_wire.RECORD
            and record.pop("policy_replay")["format"] == replay_wire.FORMAT
            and replay.document(row["record"].encode()).status == "same",
            "wrong mixed replay member",
        )
        body = reply.json()
        receipt = body.pop("receipt")
        pending = log_format.read_pending(encoded(receipt))
        require(
            encoded(body) == encoded({**record, "actions": [], **NOTICE})
            and receipt["url"] == receipt_url(subject)
            and receipt["origin"] == self.scenario.origin
            and pending.subject == subject
            and pending.event_hash == event["hash"]
            and pending.salt is not None
            and log_format.answer_commitment(
                pending.salt, log_format.answer_view(DECIDE, reply.content)
            )
            == payload["answer_sha256"],
            "wrong mixed answer",
        )
        bound = None
        if key is not None:
            secret = idempotency.derived_key(self.store.phi.hash_key)
            hashed = idempotency.key_hash(secret, person.org, person.principal, key)
            namespace, name = self.agent.id.split("/")
            fingerprint = idempotency.fingerprint(
                secret,
                "POST",
                DECIDE.split(" ", 1)[1],
                {"namespace": namespace, "name": name},
                (),
                encoded(inputs),
            )
            bound = self.store.idempotency.look_up(
                idempotency.KeyScope(person.org, person.principal), hashed
            )
            require(
                bound is not None
                and bound.state == "committed"
                and bound.status == 200
                and bound.generation == 0
                and bound.ids == (subject,)
                and bound.parts == 1
                and bound.route == DECIDE
                and bound.result_kind == "decision"
                and bound.fingerprint == fingerprint
                and not bound.part_rows,
                "wrong mixed key binding",
            )
            self._added("idempotency_keys", hashed)
        made = Original(subject, person.org, encoded(receipt), reply.content, bound)
        self.originals[subject] = made
        self.calls[person.org] += 1
        self.pending[subject] = {
            "org": person.org,
            "id": subject,
            "agent": self.agent.id,
            "priority": "routine",
            "at": row["created_at"],
            "up": 0,
            "followers": 0,
            "actions": [],
            "outputs": [],
            "input": digest(encoded(inputs)),
        }
        return made

    def signed(self, original: Original, receipt: bytes) -> None:
        proved = log_format.verify_receipt(
            receipt,
            self.trusted.root,
            self.trusted.introductions,
            pending=original.pending,
            answer=log_format.Answer(DECIDE, original.answer),
        )
        require(
            proved.note == self.head
            and proved.leaf.org == original.org
            and proved.leaf.subject == original.subject
            and "answer" not in json.loads(receipt),
            "wrong mixed proof",
        )

    def ready(self) -> None:
        # No pending 202, another subject's proof or an unverified log may seed a timed call.
        receipts = Receipts(self.store)
        self.head = self.check_heads(self.store)
        for original in self.originals.values():
            with tenancy.acting_for(original.org):
                found = receipts.find(original.subject)
            if found is None or not found.full:
                raise ValueError("missing mixed proof")
            self.signed(original, encoded(found.document))
        self.reconcile(self.store)

    def replayed(self, original: Original, body: JSON) -> None:
        self.take()
        bound = original.key
        if bound is None:
            raise ValueError("unkeyed mixed retry")
        self._unchanged(bound, self.store)
        self.signed(original, encoded(body.pop("receipt")))
        first = json.loads(original.answer)
        del first["receipt"], first["actions"]
        # Encrypted mode never opens evidence on replay. This fixture proposed no actions.
        first["replay"] = {"complete": False, "unavailable": {"evidence": "not_kept"}}
        require(encoded(body) == encoded(first), "wrong replayed answer")

    @staticmethod
    def _unchanged(bound: idempotency.KeyRow, store: AuditStore) -> None:
        scope = idempotency.KeyScope(bound.org, bound.principal)
        require(bound.confirmed_by(store.idempotency.look_up(scope, bound.key_hash)), "changed key")

    def rated(self, person: Person, original: Original, body: JSON) -> None:
        (event,) = self.take("feedback.recorded")
        subject = original.subject
        identity = event["payload"]["feedback_id"]
        row = self._added("feedback", identity)
        fields = {"rating": "up", "reporter": person.actor}
        data = {
            "feedback_id": identity,
            **fields,
            "note": None,
            "note_ref": None,
            "expected": None,
            "replaces": None,
        }
        common = {"id": identity, "decision_id": subject, "created_at": clock.utc_iso()}
        require(
            original.org == person.org
            and event["decision_id"] == subject
            and event["payload"] == {**data, "org": person.org}
            and body == {**common, **data}
            and row
            == {
                **common,
                **fields,
                "agent_id": self.agent.id,
                "expected_question": None,
                "expected_label": None,
                "superseded_by": None,
            },
            "wrong mixed feedback",
        )
        self.pending[subject]["up"] += 1

    def registered(self, person: Person, name: str, body: JSON) -> None:
        (event,) = self.take("site.registered", registry=True)
        identity = event["payload"]["site"]
        row = self._added("hub_sites", identity)
        fields = {
            "id": identity,
            "name": name,
            "status": "pending",
            "created_at": clock.utc_iso("seconds"),
            "created_by": person.principal,
            "decided_at": None,
            "note": None,
            "closed_at": None,
        }
        require(
            event["subject"] == f"site:{identity}"
            and event["payload"]
            == {
                "site": identity,
                "org": person.org,
                "name": name,
                "by": person.principal,
                "row": {"kind": "sites", "key": identity, "sha256": row_sha(row)},
            }
            and row == {**fields, "org": person.org, "decided_by": None, "closed_by": None}
            and body == {**fields, "keys": []},
            "wrong registered site",
        )

    def held(self, person: Person, reason: str, body: JSON) -> str:
        (event,) = self.take("automation.held")
        identity = str(event["payload"]["id"])
        row = self._added("automation_holds", identity)
        expected = {
            "id": identity,
            "org": person.org,
            "agent_id": None,
            "agent_digest": None,
            "reason": reason,
            "set_by": person.actor,
            "set_at": clock.utc_iso(),
        }
        require(
            event["decision_id"] == f"hold:{identity}"
            and body == event["payload"] == expected
            and row == {**expected, "lifted_by": None, "lifted_at": None},
            "wrong mixed hold",
        )
        return identity

    def lifted(self, person: Person, identity: str) -> None:
        (event,) = self.take("automation.lifted")
        fields = {"lifted_by": person.actor, "lifted_at": clock.utc_iso()}
        with self.store._db.snapshot() as db:
            row = db.one("SELECT * FROM automation_holds WHERE id = ?", (identity,))
        require(
            row is not None
            and row["org"] == person.org
            and event["decision_id"] == f"hold:{identity}"
            and event["payload"] == {"id": identity, "org": person.org, **fields}
            and all(row[k] == v for k, v in fields.items())
            and self.rows["automation_holds", identity]
            == _row_digest({**row, "lifted_by": None, "lifted_at": None}),
            "wrong mixed lift",
        )
        self.rows["automation_holds", identity] = _row_digest(row)

    def reconcile(self, store: AuditStore) -> None:
        self.quiet(store)
        require(self.rows == _image(store), "missing or unexpected mixed effects")
        for made in self.originals.values():
            if made.key is not None:
                self._unchanged(made.key, store)

    def check_heads(self, store: AuditStore) -> str:
        with store._db.snapshot() as db:
            _newest(db, self.peer, REGISTRY, self.sizes[1])
            return _newest(db, self.trusted, ENGINE, self.sizes[0])


def _trusted(store: AuditStore, scenario: Scenario, layout: Layout) -> Trusted:
    with store._db.snapshot() as db:
        leaves = db.all(
            f"SELECT leaf, introduction FROM {layout.leaves} WHERE seq IS NULL AND leaf > 0"
        )
    root = verifier_key(scenario.origin, scenario.key("log"))
    trusted = Trusted.read(scenario.origin, log_format.key_text(root), leaves, kind=layout.kind)
    require(
        len(leaves) == 1
        and trusted.entry.keys == (verifier_key(scenario.origin, scenario.key("log-next")),),
        "wrong mixed signer",
    )
    return trusted


def _newest(db: Session, trusted: Trusted, layout: Layout, events: int) -> str:
    head = db.one(layout.newest)
    if head is None:
        raise ValueError("incomplete mixed log")
    require(
        trusted.head(head["note"]).size == head["size"] == count(db, layout.leaves) == events + 2,
        "wrong signed mixed cut",
    )
    return str(head["note"])
