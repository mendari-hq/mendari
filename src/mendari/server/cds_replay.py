# SPDX-License-Identifier: Apache-2.0
"""Ordered CDS decision reservations (ADR-0037 §§2, 6).

A hook owns one key, including when its selection is empty. The parent's ids
are the ordered decision UUIDs, then three digests for the authorized base,
resolved plan and their scoped reference. Before each decision can contact a
provider, append its mapped-input and Task-target commitments and a digest
binding them to their ordinal and the previous reference. Only the next
uncommitted decision can have been attempted. No assertion, FHIR reference,
chart, card or upstream key is stored in either key table.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from mendari.core import idempotency, ids, telemetry, tenancy
from mendari.core.agent import Agent
from mendari.core.canonical import canonical
from mendari.core.decision import Decision
from mendari.core.idempotency import (
    Claim,
    ClaimFenced,
    IdempotencyKeys,
    KeyRefused,
    KeyRow,
    KeyScope,
    claiming,
)
from mendari.errors import (
    AgentNotFoundError,
    AgentValidationError,
    CdsHooksError,
    FhirError,
    PartlyDone,
    StoreBusy,
    Unavailable,
)
from mendari.providers.agent import Connection
from mendari.providers.deadline import due
from mendari.server.cds_cards import original_cards, target_commitment
from mendari.server.errors import error_response
from mendari.server.fhir_replay import FhirDecisions, configuration
from mendari.server.idempotency import (
    HEADER,
    LOOKED,
    REPLAYED_HEADER,
    SETTLE_TRIES,
    KeyConflict,
    KeyGone,
    KeyMismatch,
    semantic_query,
)
from mendari.server.limits import RateLimited
from mendari.server.shared import principal_of
from mendari.standards import cds_hooks
from mendari.standards.ehr_declarations import EhrDeclaration
from mendari.standards.fhir import iter_resources
from mendari.standards.smart import normalize_base

TEMPLATE = "/cds-services/{service_id}"
ROUTE = f"POST {TEMPLATE}"
KIND = "cds/1"
_DIGEST = re.compile("[0-9a-f]{64}")
_CHANGED = (
    "The original hook's inputs, service configuration or FHIR base changed. "
    "Reconcile the recorded decisions before starting a new hook."
)
_GONE = "The original hook's decisions were erased or cannot be verified."


def _offset(count: int, ordinal: int) -> int:
    """First commitment of this ordinal, after the ordered ids and plan digests."""
    return count + 3 + 3 * ordinal


def _instance(value: object) -> str | None:
    if isinstance(value, str) and len(value) == 36:
        with suppress(ValueError):
            parsed = uuid.UUID(value)
            if parsed.int and str(parsed) == value.lower():
                return str(parsed)
    return None


@dataclass(frozen=True)
class HookKey:
    scope: KeyScope
    secret: bytes = field(repr=False)
    hashed: str
    fingerprint: str
    derived: bool
    base: str

    @classmethod
    def read(
        cls, http: Request, secret: bytes, service: str, body: Mapping[str, Any]
    ) -> HookKey | None:
        caller = principal_of(http)
        scope = KeyScope(caller.org or tenancy.DEFAULT_ORG, caller.id)
        raw = http.headers.get(HEADER)
        instance = _instance(body.get("hookInstance"))
        if raw is None and instance is None:
            return None
        if len(http.headers.getlist("content-type")) > 1:
            raise KeyRefused("send only one Content-Type")
        params = {"service_id": service}
        try:
            if raw is not None:
                hashed = idempotency.key_hash(
                    secret, scope.org, scope.principal, idempotency.parse_key(raw)
                )
                fingerprint = idempotency.fingerprint(
                    secret, "POST", TEMPLATE, params, semantic_query(http), canonical(body).encode()
                )
            else:
                assert instance is not None
                hashed = idempotency._keyed(
                    secret, "cds-instance/1", scope.org, scope.principal, service, instance
                )
                context = body.get("context")
                drafts = context.get("draftOrders") if isinstance(context, Mapping) else None
                ordered = [
                    (i, order.get("resourceType"), order.get("id"))
                    for i, order in enumerate(iter_resources(drafts))
                ]
                fingerprint = idempotency._keyed(
                    secret,
                    "cds-fingerprint/1",
                    service,
                    instance,
                    canonical(body.get("hook")),
                    canonical(context),
                    canonical(ordered),
                )
            server = body.get("fhirServer")
            base = normalize_base(server) if isinstance(server, str) else None
            authorized = idempotency._keyed(secret, "cds-base/1", hashed, canonical(base or server))
        except (ValueError, RecursionError):
            raise KeyRefused("the hook cannot be fingerprinted") from None
        return cls(scope, secret, hashed, fingerprint, raw is None, authorized)

    def _proof(self, *references: str) -> str:
        return idempotency._keyed(
            self.secret,
            "cds-reference/1",
            self.scope.org,
            self.scope.principal,
            self.hashed,
            ROUTE,
            KIND,
            self.fingerprint,
            *references,
        )

    def reserve_ids(self, count: int, plan: str) -> tuple[str, ...]:
        names = tuple(str(ids.uuid4()) for _ in range(count))
        initial = (*names, self.base, plan)
        return (*initial, self._proof(*initial))

    def check(self, row: KeyRow, *, same_request: bool = True) -> int:
        """Validate every ordinal and reference before reading a decision or taking over."""
        n = row.parts
        names = row.ids[:n]
        if (
            (row.org, row.principal, row.key_hash)
            != (self.scope.org, self.scope.principal, self.hashed)
            or row.result_kind != KIND
            or row.route != ROUTE
            or row.fingerprint != self.fingerprint
            or not 0 <= n <= cds_hooks.MAX_ORDERS
            or len(set(names)) != n
            or any(_instance(name) != name for name in names)
            or len(row.ids) < n + 3
            or any(not _DIGEST.fullmatch(d) for d in row.ids[n:])
            or row.ids[n + 2] != self._proof(*row.ids[: n + 2])
            or row.state not in idempotency.STATES
            or row.status != (200 if row.state == "committed" else None)
        ):
            raise KeyGone(_GONE)
        done = n if row.state == "committed" else 0
        if n > 1:
            done = n - len(row.uncommitted_parts())
            expected = {
                i: (name, "committed" if i < done else "reserved") for i, name in enumerate(names)
            }
            if row.part_rows != expected or (done == n) != (row.state == "committed"):
                raise KeyGone(_GONE)
        elif row.part_rows:
            raise KeyGone(_GONE)
        attempts, extra = divmod(len(row.ids) - n - 3, 3)
        if (
            extra
            or not done <= attempts <= min(n, done + 1)
            or (row.state == "partial" and not done)
            or (row.state == "released" and done)
        ):
            raise KeyGone(_GONE)
        for i in range(attempts):
            at = _offset(n, i)
            prior, work, target, proof = row.ids[at - 1 : at + 3]
            if self._proof(prior, names[i], work, target) != proof:
                raise KeyGone(_GONE)
        if same_request and row.ids[n] != self.base:
            raise KeyConflict(_CHANGED)
        return done

    def binding(
        self, row: KeyRow, ordinal: int, data: Mapping[str, Any], refs: Mapping[str, Any]
    ) -> tuple[str, ...]:
        subject = row.ids[ordinal]
        at = _offset(row.parts, ordinal)
        prior = row.ids[at - 1]
        work = idempotency._keyed(self.secret, "cds-work/1", prior, subject, canonical(data))
        target = target_commitment(self.secret, subject, refs)
        added = (work, target, self._proof(prior, subject, work, target))
        if len(row.ids) == at:
            return added
        if row.ids[at:] != added:
            raise KeyConflict(_CHANGED)
        return ()


@dataclass
class Progress:
    """One live owner. Only its current child is visible to Decision.decide."""

    keys: IdempotencyKeys
    key: HookKey
    row: KeyRow
    done: int
    lease_s: float
    deadline_s: float
    connection: Callable[[str, str], Connection | None] | None = field(repr=False)

    def claim(self) -> Claim:
        return Claim(
            self.keys,
            self.key.scope,
            self.key.hashed,
            self.key.fingerprint,
            ROUTE,
            "decision",
            generation=self.row.generation,
            owner=self.row.claim,
            bound=self.row,
            ids=self.row.ids[self.done : self.done + 1] if self.row.parts else (),
            parts=self.row.uncommitted_parts(),
            connection_for=self.connection,
        )

    @contextmanager
    def next_decision(self, ordinal: int) -> Iterator[None]:
        if ordinal != self.done:
            raise KeyGone(_GONE)
        child = self.claim()
        child.decision_deadline = due(self.deadline_s)

        def bind(data: Mapping[str, Any], refs: Mapping[str, Any]) -> None:
            more = self.key.binding(self.row, ordinal, data, refs)
            self.row = self.keys.bind_part(child, more, lease_s=self.lease_s)
            child.bound = self.row

        child.before_fhir = bind
        with claiming(child):
            try:
                yield
            except Unavailable:
                # A fault after recording cannot mean this ordinal was undecided.
                if child.committed or child.unconfirmed:
                    raise PartlyDone("connection") from None
                raise
        if not child.committed:
            # A confirmed earlier record must still belong to this exact owner.
            child.finish_reserved(fenced=child.fenced, missing_counts=True)
        self.done += 1
        if self.row.parts > 1:
            children = dict(self.row.part_rows)
            children[ordinal] = (child.ids[0], "committed")
            self.row = replace(self.row, part_rows=children)

    def yield_work(self) -> bool:
        """Only for a known interruption. A crash or unknown COMMIT keeps the lease."""
        claim = self.claim()
        try:
            if self.done:
                ended = self.keys.partial(claim)
            elif len(self.row.ids) > self.row.parts + 3:
                ended = self.keys.release(claim)  # a previous owner may have asked upstream
            else:
                ended = self.keys.forget(claim)
        except Unavailable:
            return False  # still busy, leave the lease to run
        if not ended:
            # A winner may already have completed the rest of the orders.
            # Settle from its row before issuing any partial warning.
            raise ClaimFenced("the hook was taken over before it could be yielded")
        return True


@dataclass(frozen=True)
class Hook:
    routes: FhirDecisions
    secret: bytes = field(repr=False)
    lease_s: float
    most: int
    charge: Callable[[int], None]
    stopped: Callable[[Unavailable], None]
    decision_for: Callable[[str], Decision]
    agent: Agent
    links: cds_hooks.CardLinks
    declared: EhrDeclaration | None
    http: Request = field(repr=False)
    body: Mapping[str, Any] = field(repr=False)

    def _said(self, outcome: str) -> None:
        telemetry.count_idempotency(outcome)
        self.http.state.idempotency = outcome

    def _unkeyed(self) -> dict[str, Any]:
        return cds_hooks.invoke(
            self.decision_for(self.agent.id),
            self.body,
            most=self.most,
            charge=self.charge,
            links=self.links,
            declared=self.declared,
            stopped=self.stopped,
        )

    def invoke(self) -> dict[str, Any] | Response:
        key = HookKey.read(self.http, self.secret, cds_hooks.service_id(self.agent), self.body)
        if key is None:
            return self._unkeyed()
        cds_hooks.access_token(self.body)  # refreshed credentials are still checked on a hit
        try:
            return self._settle(key)
        except KeyConflict as error:
            self._said("conflict")
            return error_response(self.http.url.path, 409, error)
        except KeyGone as error:
            self._said("erased")
            return error_response(self.http.url.path, 410, error)

    def _resolve(
        self, key: HookKey, *, resuming: bool
    ) -> tuple[Decision, cds_hooks.Selection, str, Callable[[str, str], Connection | None] | None]:
        """Resolve a new plan or prove a takeover is still about the same work."""
        try:
            decision = self.decision_for(self.agent.id)
            site = decision.site_map()
            selection = cds_hooks.select(
                decision.agent,
                self.body,
                most=self.most,
                site_codes=None if site is None else site.sets,
            )
        except (AgentNotFoundError, AgentValidationError, CdsHooksError, FhirError):
            if resuming:
                raise KeyConflict(_CHANGED) from None
            raise
        self.routes.store.check_writable()
        connection = None
        revision = None
        if self.routes.connections is not None and decision.agent_providers():
            revision, connection = self.routes.connections.for_decision(
                key.scope.org, self.agent.id
            )
        plan = idempotency._keyed(
            self.secret,
            "cds-plan/1",
            key.hashed,
            *configuration(decision, site, revision),
            canonical(None if self.declared is None else self.declared.stamp()),
            canonical(list(enumerate(selection.orders))),
        )
        return decision, selection, plan, connection

    def _settle(self, key: HookKey) -> dict[str, Any] | Response:
        keys = self.routes.store.idempotency
        state = self.http.scope["state"]
        row = state.pop(LOOKED) if LOOKED in state else keys.look_up(key.scope, key.hashed)
        for _ in range(SETTLE_TRIES):
            if row is not None:
                if row.fingerprint != key.fingerprint or row.route != ROUTE:
                    self._said("mismatch")
                    if key.derived:
                        # Only an intact earlier operation justifies the protocol's
                        # exception for an EHR that reused a hook instance.
                        replace(key, fingerprint=row.fingerprint).check(row, same_request=False)
                        return self._unkeyed()
                    return error_response(
                        self.http.url.path,
                        422,
                        KeyMismatch("this key was used for another request"),
                    )
                answer = self._settled(key, row)
                if answer is not None:
                    return answer
            # Admission is charged on this path. A guard-admitted free hit only
            # reaches _settled, never a new fetch, reservation or takeover.
            decision, selection, plan, connection = self._resolve(key, resuming=row is not None)
            if row is None:
                references = key.reserve_ids(selection.count, plan)
                row, ours = keys.reserve(
                    key.scope,
                    key.hashed,
                    fingerprint=key.fingerprint,
                    route=ROUTE,
                    result_kind=KIND,
                    ids=references,
                    part_ids=references[: selection.count],
                    lease_s=self.lease_s,
                )
                if not ours:
                    continue
                self._said("new")
            else:
                if row.parts != selection.count or row.ids[row.parts + 1] != plan:
                    raise KeyConflict(_CHANGED)
                row = keys.take_over(key.scope, key.hashed, observed=row, lease_s=self.lease_s)
                if row is None:
                    row = keys.look_up(key.scope, key.hashed)
                    continue
                self._said("takeover")
            done = key.check(row)
            if row.parts != selection.count or row.ids[row.parts + 1] != plan:
                raise KeyConflict(_CHANGED)
            progress = Progress(
                keys, key, row, done, self.lease_s, self.routes.deadline_s, connection
            )
            try:
                return self._work(decision, selection, progress)
            except ClaimFenced:
                winner = keys.look_up(key.scope, key.hashed)
                if winner is not None:
                    settled = self._settled(key, winner)
                    if settled is not None:
                        return settled
                break
        raise StoreBusy("row", "the hook reservation changed while settling")

    def _settled(self, key: HookKey, row: KeyRow) -> Response | None:
        done = key.check(row)
        if row.state == "committed":
            cards = [*self._cards(key, row, done), *cds_hooks.more_orders(self.body)]
            self._said("replayed")
            return JSONResponse({"cards": cards}, headers={REPLAYED_HEADER: "true"})
        if row.live:
            self._said("conflict")
            reply = error_response(
                self.http.url.path, 409, KeyConflict("another request with this key is under way")
            )
            reply.headers["Retry-After"] = str(row.remaining_s)
            return reply
        return None

    def _cards(self, key: HookKey, row: KeyRow, done: int) -> list[dict[str, Any]]:
        try:
            histories = self.routes.store.replay_hook(row.ids[:done], row.org)
        except (KeyError, ValueError, TypeError, RecursionError):
            raise KeyGone(_GONE) from None
        if histories is None or any(h.body["agent"]["id"] != self.agent.id for h in histories):
            raise KeyGone(_GONE)
        return original_cards(
            self.routes,
            getattr(self.http.app.state, "agent_store", None),
            self.links,
            self.body,
            histories,
            row,
            key.secret,
            targets=row.ids[_offset(row.parts, 0) + 1 :: 3],
        )

    def _work(
        self,
        decision: Decision,
        selection: cds_hooks.Selection,
        progress: Progress,
    ) -> dict[str, Any]:
        try:
            if not selection.count:
                cds_hooks.validate(self.body, selection)
                progress.keys.acknowledge(progress.claim())
                return {"cards": cds_hooks.more_orders(self.body)}
            previous = (
                self._cards(progress.key, progress.row, progress.done) if progress.done else []
            )
            result = cds_hooks.invoke(
                decision,
                self.body,
                selection=selection,
                start=progress.done,
                claim_for=progress.next_decision,
                charge=self.charge,
                links=self.links,
                declared=self.declared,
                stopped=self.stopped,
            )
        except PartlyDone:
            raise
        except (Unavailable, RateLimited, FhirError, KeyGone, KeyConflict):
            if progress.yield_work():
                self._said("released")
            raise
        if progress.done < selection.count and progress.yield_work():
            self._said("released")
        return {"cards": [*previous, *result["cards"]]}
