# SPDX-License-Identifier: Apache-2.0
"""The registry's signer and the proofs that a pull reads (ADR-0039, point 10).

The engine and registry share the integrator and proof algorithms. Only the registry serves
a list of withdrawals. A pull can name the exact heartbeat whose note it already holds.
Every proof is made from a snapshot, behind a committed signature. No public read trusts
an event's claim to be public without checking its subject, payload and inclusion.
"""

from __future__ import annotations

import base64
import bisect
import json
import logging
import os
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import FastAPI, Query, Request, Response
from fastapi.responses import JSONResponse

from mendari import log_format as fmt
from mendari import settings
from mendari.core import clock
from mendari.core.audit import LAG_COUNTED, LOG_ORIGIN, LOG_ROOT, lag_of
from mendari.core.db import Session, db_now, within
from mendari.core.log import REGISTRY, identity
from mendari.core.log.heads import REGISTRY_HEAD, Trusted, check_registry_time, verifier_key
from mendari.core.log.integrator import ROOT_NOTE, Integrator
from mendari.core.log.receipts import (
    MOST_STREAM_PAGE,
    STREAM_PAGE,
    Signal,
    tile_named,
    tiles_at,
)
from mendari.core.log.runner import LogRunner, run_scheduled
from mendari.core.log.tiles import (
    Tiles,
    Walk,
    entry_of,
    recall_document,
    stored_tiles,
    stream_of,
    walked,
)
from mendari.errors import HubError, MendariError
from mendari.hub import acceptance, publications, yank
from mendari.hub.paging import pages

if TYPE_CHECKING:
    from mendari.hub.registry import RegistryStore, Viewer

logger = logging.getLogger("mendari.registry.log")
_NO_LOG = "this registry has no signed log"
_PENDING = "the registry's signed log is catching up"
_NO_ENTRY = "no such entry in the public log"
_LATEST = " ORDER BY size DESC, time DESC LIMIT 1"
_LAST_SEQ = (
    "SELECT seq FROM hub_log_leaves WHERE leaf < ? AND seq IS NOT NULL ORDER BY leaf DESC LIMIT 1"
)
_HEADS_PAGE = 500  # signed heads `check_history` reads at a time
_PUBLIC = frozenset({fmt.AGENT_PUBLISHED, fmt.AGENT_YANKED})
_LABELS = frozenset(
    {
        "namespace.created",
        "namespace.publisher_type_set",
        "key.added",
        "key.revoked",
        "agent.reviewed",
        "agent.accepted",
        "evaluation.published",
        "evaluation.superseded",
    }
)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _document(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()


def check_history(db: Session) -> None:
    """The operator verifies even an old signed head that concealed a withdrawal (§10.4).

    A pull can check only the list it received against its signed hash. Here the whole
    chain is available. Walk it independently of the integrator's saved checkpoint, and
    compare each commitment to the set at exactly its signed size.
    """
    if REGISTRY.leaves not in db.relations([REGISTRY.leaves]):
        return  # a read-only open of an earlier release
    meta = {
        row["key"]: row["value"]
        for row in db.all(
            "SELECT key, value FROM hub_meta WHERE key IN (?, ?, ?, ?, ?)",
            (LOG_ORIGIN, LOG_ROOT, ROOT_NOTE, identity.EXPECTED, identity.ACCEPTANCE),
        )
    }
    last = db.one("SELECT MAX(leaf) AS leaf FROM hub_log_leaves")
    if LOG_ORIGIN not in meta or not last or not isinstance(last["leaf"], int):
        raise fmt.LogRefused(fmt.BRIDGE, 0)
    size = last["leaf"] + 1
    origin = meta[LOG_ORIGIN]
    identity.bound(meta)
    signed = db.one("SELECT 1 AS held FROM hub_log_heads LIMIT 1") is not None
    if signed != (LOG_ROOT in meta):
        raise fmt.LogRefused(fmt.KEYS)
    begun = size > 1 or signed or db.one("SELECT 1 AS held FROM hub_log_tiles LIMIT 1")
    tree = stored_tiles(db, size if begun else 0, layout=REGISTRY)
    checked = walked(db, origin, tree, size, None, size, layout=REGISTRY)
    if not signed:
        if checked.walk.keys:
            raise fmt.LogRefused(fmt.KEYS)
        return
    introductions = [{"leaf": at, "introduction": note} for at, note in checked.walk.keys]
    trusted = Trusted.read(origin, meta[LOG_ROOT], introductions, kind=REGISTRY.kind)
    held = _Heads(trusted, size, tree, checked.walk)
    for page in pages(db, REGISTRY_HEAD, ("size", "time"), _HEADS_PAGE):
        held.take(page)


class _Heads:
    """Every signed head, oldest first, held to the tree and the events the log walked."""

    def __init__(self, trusted: Trusted, size: int, tree: Tiles, walk: Walk) -> None:
        self.trusted, self.size, self.tree, self.walk = trusted, size, tree, walk
        self.indices = [item.index for item in walk.recalls.values()]
        self.count, self.time = 0, 0
        self.recalls: bytes | None = fmt.recalls_hash([])

    def take(self, page: list[dict[str, Any]]) -> None:
        for row in page:
            head = self.trusted.head(row["note"])
            if (head.size, head.time, head.root) != (row["size"], row["time"], row["root"]):
                raise fmt.LogRefused(fmt.FORK, head.size)
            if head.size > self.size or Tiles(head.size, self.tree.tile).root() != head.root:
                raise fmt.LogRefused(fmt.TILES, head.size)
            if head.time < self.time or (
                row["event_time"] is not None and head.time < fmt.ms(row["event_time"])
            ):
                raise fmt.LogRefused(fmt.TIME, head.size)
            self.time = head.time
            covered = bisect.bisect_left(self.indices, head.size)
            if covered != self.count:
                self.count = covered
                self.recalls = self.walk.recall_hash(head.size)
            if head.recalls != self.recalls:
                raise fmt.LogRefused(fmt.RECALLS, head.size)


def _public(row: Mapping[str, Any]) -> None:
    """Only a closed public statement, never a legacy or private event with extra fields."""
    kind = row["event"]
    if kind not in _PUBLIC or not row["leaf"]:
        raise HubError(_NO_ENTRY, 404)
    payload = fmt.parsed(row["payload"].encode())
    if not isinstance(payload, dict):
        raise fmt.LogRefused(fmt.MALFORMED, row["leaf"])
    try:
        publications.check_event(kind, row["decision_id"], payload, None)
    except HubError:
        code = fmt.ARTIFACT if kind == fmt.AGENT_PUBLISHED else fmt.RECALLS
        raise fmt.LogRefused(code, row["leaf"]) from None


@dataclass(frozen=True)
class Snapshot:
    db: Session
    trusted: Trusted
    head: fmt.Head
    note: str
    tree: Tiles
    introduction: str | None

    def proved(self, row: Mapping[str, Any]) -> dict[str, Any]:
        """Check the proof and the payload against the signed tree before releasing either."""
        index = row["leaf"]
        entry = entry_of(self.head.origin, row, REGISTRY)
        proof = fmt.inclusion_proof(self.tree.levels, index, self.head.size)
        fmt.verify_inclusion(index, self.head.size, fmt.leaf_hash(entry), proof, self.head.root)
        if row["event"] is not None and index:
            made = fmt.event_hash(
                row["prev_hash"],
                row["decision_id"],
                row["event"],
                row["payload"],
                row["created_at"],
            )
            if made != row["hash"] or stream_of(row, REGISTRY) != row["org"]:
                raise fmt.LogRefused(fmt.EVENT_HASH, index)
        return {"index": index, "leaf": _b64(entry), "proof": [_b64(item) for item in proof]}

    def receipt(self, version: str) -> bytes:
        rows = self.db.all(
            REGISTRY.joined + "WHERE e.subject = ? AND e.event = 'agent.published' "
            "AND l.leaf > 0 AND l.leaf < ? LIMIT 2",
            (version, self.head.size),
        )
        if not rows:
            raise HubError(_NO_ENTRY, 404)
        if len(rows) != 1:
            raise fmt.LogRefused(fmt.ARTIFACT)
        row = rows[0]
        _public(row)
        receipt = _document(
            {
                "format": fmt.RECEIPT_FORMAT,
                "origin": self.head.origin,
                **self.proved(row),
                "head": self.note,
                "event": {"payload": row["payload"]},
            }
        )
        if len(receipt) > fmt.MAX_RECEIPT_BYTES:
            raise fmt.LogRefused(fmt.TOO_LARGE)
        return receipt

    def withdrawals(self) -> list[fmt.Recall]:
        # Order in Python so neither a database's collation nor the order of commits sets it.
        rows = self.db.all(
            "SELECT e.subject, l.leaf, e.hash FROM hub_log_leaves l "
            "JOIN hub_events e ON e.seq = l.seq "
            "WHERE l.leaf > 0 AND l.leaf < ? AND e.event = 'agent.yanked' LIMIT ?",
            (self.head.size, fmt.MAX_RECALLS_BYTES // 64 + 1),
        )
        items = sorted(
            (fmt.Recall(row["subject"], row["leaf"], row["hash"]) for row in rows),
            key=lambda item: item.version,
        )
        if fmt.recalls_hash(items) != self.head.recalls:
            raise fmt.LogRefused(fmt.RECALLS, self.head.size)
        return items

    def recalls(self) -> bytes:
        items = self.withdrawals()
        document = recall_document(self.head.origin, self.head.size, items)
        fmt.read_recalls(document)
        return document

    def visible(self, rows: list[dict[str, Any]], namespace: str | None) -> bool:
        """Check the visibility of a whole bundle in one claim query at most."""
        claims = set()
        for row in rows:
            if not row["leaf"] or row["seq"] is None:
                continue
            if not row["org"] or row["event"] in ("site.ticket_issued", "report.shared"):
                return False
            if row["org"] == namespace:
                continue
            if row["event"] not in _PUBLIC | _LABELS:
                return False
            claims.add(row["org"])
        if not claims:
            return True
        marks = ", ".join("?" for _ in claims)
        return (
            self.db.one(
                "SELECT 1 AS hidden FROM hub_claims WHERE status <> 'approved' "
                f"AND namespace IN ({marks}) LIMIT 1",
                tuple(sorted(claims)),
            )
            is None
        )

    def entry(self, index: int, namespace: str | None) -> dict[str, Any]:
        row = self.db.one(
            REGISTRY.joined + "WHERE l.leaf = ? AND l.leaf < ?", (index, self.head.size)
        )
        if row is None or not self.visible([row], namespace):
            raise HubError(_NO_ENTRY, 404)
        item = self.proved(row)
        if row["leaf"] and row["event"] in _PUBLIC:
            _public(row)
            item["payload"] = row["payload"]
        elif row["leaf"] and row["org"] and row["org"] == namespace:
            item["payload"] = row["payload"]
        return {"head": self.note, **item}

    def stream(self, namespace: str, start: int, limit: int) -> dict[str, Any]:
        rows = self.db.all(
            REGISTRY.joined + "WHERE l.org = ? AND l.leaf >= ? AND l.leaf < ? "
            "ORDER BY l.leaf LIMIT ?",
            (namespace, start, self.head.size, limit),
        )
        if not self.visible(rows, namespace):
            raise fmt.LogRefused(fmt.ORG_WALK)
        return {
            "org": namespace,
            "head": self.note,
            "leaves": [{**self.proved(row), "payload": row["payload"]} for row in rows],
        }

    def tile(self, path: str, namespace: str | None) -> bytes:
        part, _, rest = path.partition("/")
        named = tile_named(rest) if len(rest) <= 64 else None
        if named is None:
            raise HubError(_NO_ENTRY, 404)
        number, width = named
        first = number * fmt.TILE_WIDTH
        if part == "entries":
            if width != min(fmt.TILE_WIDTH, self.head.size - first):
                raise HubError(_NO_ENTRY, 404)
            rows = self.db.all(
                REGISTRY.joined + "WHERE l.leaf >= ? AND l.leaf < ? ORDER BY l.leaf",
                (first, first + width),
            )
            if len(rows) != width or not self.visible(rows, namespace):
                raise HubError(_NO_ENTRY, 404)
            entries = []
            for row in rows:
                self.proved(row)
                entries.append(entry_of(self.head.origin, row, REGISTRY))
            return fmt.entries_bundle(entries)
        if part not in ("0", "1", "2", "3", "4", "5", "6", "7"):
            raise HubError(_NO_ENTRY, 404)
        level = int(part)
        count = self.head.size >> (fmt.TILE_HEIGHT * level)
        if width != min(fmt.TILE_WIDTH, count - first):
            raise HubError(_NO_ENTRY, 404)
        tile = self.tree.linked_tile(level, number)
        # This request serves just one tile, so check its ancestors here too.
        while width == fmt.TILE_WIDTH:
            number //= fmt.TILE_WIDTH
            level += 1
            parent = self.tree.linked_tile(level, number)
            width = len(parent) // fmt.HASH_BYTES
        return tile


class RegistryLog:
    """One app's registry log. The signing keys and origin come from outside its database."""

    def __init__(self, store: RegistryStore):
        self._db = store._db
        self.config = settings.registry_log_settings()
        self._acceptance = yank.registry_key() if self.config.key is not None else None
        if self.config.key is not None and self._acceptance is None:
            raise MendariError(f"{settings.REGISTRY_LOG_KEY} requires {yank.KEY_ENV}")
        self._writer = self.integrator()
        self._runner = LogRunner(
            self,
            self.config,
            integrator=self._writer,
            signal=Signal(),
            alert=self._alert,
            heartbeat_on_start=True,
        )
        self._turning = threading.Lock()
        self._hosted = bool(os.environ.get("VERCEL"))

    def integrator(self) -> Integrator:
        return Integrator(
            self,
            self.config.key,
            self.config.next_key,
            origin=self.config.origin,
            introduce_root=self._signed_root,
            acceptance_key=(
                None
                if self._acceptance is None
                else self._acceptance.public_key().public_bytes_raw()
            ),
        )

    def _signed_root(self, key: fmt.VerifierKey, time: int) -> str:
        seed = self.config.key
        if (
            seed is None
            or self._acceptance is None
            or self.config.origin != key.name
            or verifier_key(key.name, seed) != key
            or not acceptance.permits_root(self._acceptance.public_key(), key)
        ):
            raise fmt.LogRefused(fmt.KEYS)
        return fmt.signed(fmt.root_text(key.name, key, time), key.name, [self._acceptance])

    def root(self, view: Snapshot) -> str:
        if self._acceptance is None:
            raise HubError(_NO_LOG, 404)
        note = view.introduction
        if not note:
            raise fmt.LogRefused(fmt.KEYS)
        public = self._acceptance.public_key().public_bytes_raw()
        if fmt.root_entry(note, public) != view.trusted.root:
            raise fmt.LogRefused(fmt.KEYS)
        return note

    def start(self) -> None:
        if self.config.key is not None and not self._hosted and self._db.refusal is None:
            self._runner.start()

    def stop(self) -> None:
        self._runner.stop()

    @staticmethod
    def _alert(kind: str, why: str) -> None:
        logger.error("registry log alert %s", kind)

    def log_lag(self) -> dict[str, int]:
        with self._db.snapshot() as db:
            row = db.one(
                f"SELECT COUNT(*) AS behind, MIN(created_at) AS oldest, {db_now(db.kind)} "
                "AS db_now FROM (SELECT created_at FROM hub_events WHERE seq > COALESCE("
                "(SELECT l.seq FROM hub_log_leaves l WHERE l.leaf < "
                "(SELECT MAX(size) FROM hub_log_heads) AND l.seq IS NOT NULL "
                "ORDER BY l.leaf DESC LIMIT 1), "
                "(SELECT seq FROM hub_log_leaves WHERE leaf = 0), 0) "
                f"ORDER BY seq LIMIT {LAG_COUNTED}) past"
            )
        return lag_of(row)

    def scheduled(self, budget_s: float) -> tuple[dict[str, Any], str | None]:
        return run_scheduled(
            self,
            self.config,
            integrator=self.integrator(),
            budget_s=budget_s,
            heartbeat_on_turn=True,
        )

    def after_write(self) -> None:
        """Take one bounded turn after a hosted write. A missed turn is the schedule's."""
        if not self._hosted or self.config.key is None or not self._turning.acquire(blocking=False):
            return
        try:
            # Keep a checked prefix across calls to the same warm instance.
            with within(clock.monotonic() + 2):
                turn = self._writer.turn()
            if turn.alert is not None:
                self._alert(turn.alert, turn.why or turn.alert)
        except Exception as error:
            logger.warning("registry log update failed (%s)", type(error).__name__)
        finally:
            self._turning.release()

    @contextmanager
    def snapshot(self, size: int | None = None, time: int | None = None) -> Iterator[Snapshot]:
        if self.config.key is None:
            raise HubError(_NO_LOG, 404)
        if self._db.refusal is not None:
            raise self._db.refusal
        with self._db.snapshot() as db:
            meta = {
                row["key"]: row["value"]
                for row in db.all(
                    "SELECT key, value FROM hub_meta WHERE key IN (?, ?, ?, ?, ?)",
                    (LOG_ORIGIN, LOG_ROOT, ROOT_NOTE, identity.EXPECTED, identity.ACCEPTANCE),
                )
            }
            if meta.get(LOG_ORIGIN) != self.config.origin:
                raise fmt.LogRefused(fmt.ORIGIN)
            newest = db.one(REGISTRY_HEAD + _LATEST)
            if not newest or LOG_ROOT not in meta:
                raise HubError(_PENDING, 503)
            # Never present a head as current while a committed withdrawal remains unsigned.
            # Heartbeat proofs for an exact historical note stay addressable.
            if size is None and db.one(
                f"SELECT 1 AS pending FROM hub_events WHERE seq > ({_LAST_SEQ}) "
                "AND event IN ('agent.yanked', 'agent.recalled', 'agent.deleted', "
                "'namespace.approved') LIMIT 1",
                (newest["size"],),
            ):
                raise HubError(_PENDING, 503)
            row = newest
            if size is not None:
                exact = " AND time = ?" if time is not None else ""
                row = db.one(
                    REGISTRY_HEAD + " WHERE size = ?" + exact + _LATEST,
                    (size, time) if time is not None else (size,),
                )
                if row is None:
                    raise HubError("no such signed registry head", 404)
            leaves = db.all(
                "SELECT leaf, introduction FROM hub_log_leaves WHERE seq IS NULL AND leaf > 0 "
                "ORDER BY leaf LIMIT ?",
                (fmt.MAX_INTRODUCTIONS + 1,),
            )
            if len(leaves) > fmt.MAX_INTRODUCTIONS:
                raise fmt.LogRefused(fmt.TOO_LARGE)
            trusted = Trusted.read(meta[LOG_ORIGIN], meta[LOG_ROOT], leaves, kind=REGISTRY.kind)
            pair = identity.bound(meta)
            if pair is not None:
                first, signer = pair
                if (
                    trusted.root.keys != (first,)
                    or self._acceptance is None
                    or self._acceptance.public_key().public_bytes_raw() != signer
                ):
                    raise fmt.LogRefused(fmt.KEYS)
            seeds = [key for key in (self.config.key, self.config.next_key) if key is not None]
            trusted.signers(seeds)
            head = trusted.head(row["note"])
            if (head.size, head.time, head.root) != (row["size"], row["time"], row["root"]):
                raise fmt.LogRefused(fmt.FORK, head.size)
            check_registry_time(head, row)
            tree = tiles_at(db, head.size, layout=REGISTRY)
            if tree.root() != head.root:
                raise fmt.LogRefused(fmt.TILES, head.size)
            view = Snapshot(db, trusted, head, row["note"], tree, meta.get(ROOT_NOTE))
            if size is None and not publications.withdrawals_match(
                db, {recall.version for recall in view.withdrawals()}
            ):
                raise fmt.LogRefused(fmt.RECALLS, head.size)
            yield view


def add_log_routes(app: FastAPI, log: RegistryLog, viewer: Callable[[Request], Viewer]) -> None:
    """Registry log reads inherit the registry's rate guard and no-store headers."""

    @app.exception_handler(fmt.LogRefused)
    async def invalid_log(_: Request, error: fmt.LogRefused) -> JSONResponse:
        return JSONResponse(
            {"error": error.code, "detail": "the registry log could not be verified"}, 503
        )

    @app.get("/v1/log/head")
    def log_head() -> dict[str, str]:
        """The newest signed head, withheld while a committed withdrawal is outstanding."""
        with log.snapshot() as view:
            return {"origin": view.head.origin, "note": view.note}

    @app.get("/v1/log/root")
    def log_root() -> dict[str, str]:
        """The first log key, introduced under the registry's acceptance key."""
        with log.snapshot() as view:
            return {"note": log.root(view)}

    @app.get("/v1/log/keys")
    def log_keys() -> Response:
        """The root key and the introductions of its successors."""
        with log.snapshot() as view:
            return Response(view.trusted.document(), media_type="application/json")

    @app.get("/v1/log/recalls")
    def log_recalls(size: Annotated[int, Query(ge=1, le=fmt.MAX_WHOLE)]) -> Response:
        """Every public withdrawal covered by this signed size, in commitment order."""
        with log.snapshot(size) as view:
            return Response(view.recalls(), media_type="application/json")

    @app.get("/v1/log/receipts")
    def log_receipts(
        version: Annotated[str, Query(max_length=192)],
        size: Annotated[int, Query(ge=1, le=fmt.MAX_WHOLE)],
        time: Annotated[int | None, Query(ge=0, le=fmt.MAX_WHOLE)] = None,
    ) -> Response:
        """The listed version's publication in the requested head, with its public payload."""
        if not fmt._VERSION.fullmatch(version):
            raise HubError("expected namespace/name@version", 422)
        with log.snapshot(size, time) as view:
            return Response(view.receipt(version), media_type="application/json")

    @app.get("/v1/log/proof/consistency")
    def log_consistency(
        first: Annotated[int, Query(alias="from", ge=1, le=fmt.MAX_WHOLE)],
        second: Annotated[int, Query(alias="to", ge=1, le=fmt.MAX_WHOLE)],
    ) -> dict[str, list[str]]:
        """The proof from an earlier tree to a later one, both under the newest head."""
        with log.snapshot() as view:
            if not first <= second <= view.head.size:
                raise HubError("no such pair of trees under the newest head", 404)
            proof = fmt.consistency_proof(view.tree.levels, first, second)
            return {"proof": [_b64(item) for item in proof]}

    @app.get("/v1/log/entries/{index}")
    def log_entry(request: Request, index: int) -> dict[str, Any]:
        """An entry with its inclusion proof. Only public statements expose a public payload."""
        namespace = viewer(request).namespace
        if not 0 <= index < fmt.MAX_WHOLE:
            raise HubError(_NO_ENTRY, 404)
        with log.snapshot() as view:
            return view.entry(index, namespace)

    @app.get("/v1/log/stream")
    def log_stream(
        request: Request,
        start: Annotated[int, Query(alias="from", ge=0, le=fmt.MAX_WHOLE)] = 0,
        limit: Annotated[int, Query(ge=1, le=MOST_STREAM_PAGE)] = STREAM_PAGE,
    ) -> dict[str, Any]:
        """The authenticated publisher's namespace, including its private events."""
        namespace = viewer(request).namespace
        if not namespace:
            raise HubError("a namespace's token is required", 403)
        with log.snapshot() as view:
            return view.stream(namespace, start, limit)

    @app.get("/v1/log/tile/{path:path}")
    def log_tile(request: Request, path: str) -> Response:
        """A hash tile or a bundle whose every entry this reader may see."""
        namespace = viewer(request).namespace
        with log.snapshot() as view:
            return Response(view.tile(path, namespace), media_type="application/octet-stream")
