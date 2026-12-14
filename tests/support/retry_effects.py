# SPDX-License-Identifier: Apache-2.0
"""Select the actual guarded effect, never the first commit of an HTTP request."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any

import pytest

from mendari.client import OPERATIONS, Client
from mendari.core import failpoints
from mendari.core.db import GUARD, Insert, PostgresSession, Session, Update, Write, Writes
from mendari.core.idempotency import ENGINE_TABLES, REGISTRY_TABLES, key_hash
from mendari.errors import StoreBusy
from mendari.server.idempotency import ROUTES
from tests.support.retry_transport_matrix import CALLS, Call
from tests.test_registry_retries import CASES as REGISTRY

_CALLS = {call.name: call for call in CALLS}
KEY = "synthetic-effect-cuts"
BEFORE = "db.commit.before"
SENT = "db.commit.sent"
AFTER = "db.commit.after"


@dataclass(frozen=True)
class Case:
    name: str
    call: Call
    events: tuple[str, ...]
    # Independent count of rows (or transitions into a specified state) in a fresh fixture.
    count: str = ""
    change: int = 1
    # The selected child of a two-order hook. Its first commit leaves the parent reserved.
    part: int | None = None

    @property
    def registry(self) -> bool:
        return self.name in REGISTRY

    @property
    def keys(self) -> str:
        return (REGISTRY_TABLES if self.registry else ENGINE_TABLES)[0]

    @property
    def children(self) -> str:
        return (REGISTRY_TABLES if self.registry else ENGINE_TABLES)[1]

    @property
    def chain(self) -> str:
        return "hub_events" if self.registry else "audit_events"


def _case(name: str, events: str, count: str = "", change: int = 1) -> Case:
    return Case(name, _CALLS[name], tuple(events.split()), count, change)


# The public client methods and route templates come from the independent wire fixtures.
# Specify the *business* observations separately, including groups, updates and deletions.
CASES = (
    _case("decide", "input_hash.epoch decision.created", "decisions"),
    _case("decide_fhir", "input_hash.epoch decision.created", "decisions"),
    _case("fhir_decide", "input_hash.epoch decision.created", "decisions"),
    _case("smart_decide", "input_hash.epoch decision.created", "decisions"),
    Case("cds_invoke", _CALLS["cds_invoke"], ("decision.created",), "decisions", 2, part=1),
    _case("evaluate", "eval.recorded", "eval_reports"),
    _case("card_feedback", "card.feedback"),
    _case("ask_action", "action.proposed"),
    _case("start", "action.started"),
    _case("receipt", "action.effected"),
    _case("hold", "automation.held", "automation_holds"),
    _case("lift", "automation.lifted", "automation_holds WHERE lifted_at IS NOT NULL"),
    _case("outcome", "outcome.recorded", "decisions WHERE observed_label = 'refill'"),
    _case(
        "review",
        "review.resolved output.resolved output.resolved action.resolved action.resolved",
        "decisions WHERE review_status = 'resolved'",
    ),
    _case("feedback", "feedback.recorded", "feedback"),
    _case("erase", "note.erased " * 5 + "input.erased", "decision_inputs", -1),
    _case("grade", "written.graded", "written_assignments WHERE graded_at IS NOT NULL"),
    _case("acknowledge_notice", "notice.acknowledged"),
    _case("approve_automation", "governance.approved", "governance_approvals"),
    _case(
        "revoke_approval", "governance.revoked", "governance_approvals WHERE revoked_at IS NOT NULL"
    ),
    _case("approve_registry_agent", "registry_agent.approved", "registry_approvals"),
    _case(
        "revoke_registry_approval",
        "registry_agent.revoked",
        "registry_approvals WHERE revoked_at IS NOT NULL",
    ),
    _case("set_connection", "agent_connection.set", "agent_connections WHERE endpoint IS NOT NULL"),
    _case(
        "clear_connection", "agent_connection.cleared", "agent_connections WHERE endpoint IS NULL"
    ),
    _case("request_access", "access.requested", "access_requests"),
    _case(
        "handle_access_request",
        "access.handled membership.created",
        "access_requests WHERE outcome = 'granted'",
    ),
    _case("create_invitation", "invitation.created", "invitations"),
    _case(
        "accept_invitation",
        "invitation.accepted membership.created",
        "invitations WHERE accepted_at IS NOT NULL",
    ),
    _case("revoke_invitation", "invitation.revoked", "invitations WHERE revoked_at IS NOT NULL"),
    _case("create_api_key", "key.created", "api_keys"),
    _case("rotate_api_key", "key.created key.rotated", "api_keys WHERE replaced_by IS NOT NULL"),
    _case("revoke_api_key", "key.revoked", "api_keys WHERE revoked_at IS NOT NULL"),
    _case("remove_membership", "membership.removed", "memberships WHERE removed_at IS NOT NULL"),
    _case(
        "set_membership_roles",
        "membership.roles_changed",
        "memberships WHERE roles = '[\"reviewer\"]'",
    ),
    _case("register_client", "client.registered", "oauth_clients"),
    _case("replace_client_keys", "client.keys_replaced", "oauth_clients WHERE keys_version = 1"),
    _case("revoke_client", "client.revoked", "oauth_clients WHERE revoked_at IS NOT NULL"),
    _case("copy_agent", "store_version.created", "store_versions"),
    _case("edit_version", "store_version.created", "store_versions"),
    _case("upload_archive", "store_version.created", "store_versions"),
    _case("pull_agent", "store_version.created", "store_versions"),
    _case("begin_upload", "", "store_uploads"),
    _case("upload_part", "", "store_upload_parts"),
    _case("complete_upload", "store_version.created", "store_versions"),
    _case("build_improvement", "store_dataset.created", "store_datasets"),
    _case("add_dataset", "store_dataset.created", "store_datasets"),
    _case("create_job", "store_job.created", "store_jobs"),
    _case("advance_job", "", "store_jobs WHERE done = 1 AND done < total AND report_id IS NULL"),
    _case("test_version", ""),
    _case("decide_proposed_test", "store_dataset.proposal_accepted", "store_proposals"),
    _case("add_store_key", "store_key.added", "store_keys"),
    _case("revoke_store_key", "store_key.revoked", "store_keys WHERE revoked_at IS NOT NULL"),
    _case("promote_version", "store_version.promoted", "store_promotions"),
    _case(
        "retire_promotion", "store_version.retired", "store_promotions WHERE retired_at IS NOT NULL"
    ),
    _case(
        "withdraw_version", "store_version.withdrawn", "store_versions WHERE state = 'withdrawn'"
    ),
    *(
        Case(name, _CALLS[name], tuple(REGISTRY[name][1]), count)
        for name, count in (
            ("claim_namespace", "hub_claims"),
            ("add_publisher_key", "hub_keys"),
            ("mint_publisher_token", "hub_publisher_tokens"),
            ("revoke_publisher_token", "hub_publisher_tokens WHERE revoked_at IS NOT NULL"),
            ("register_site", "hub_sites"),
            ("add_site_key", "hub_site_keys"),
            ("revoke_site_key", "hub_site_keys WHERE revoked_at IS NOT NULL"),
            ("decide_site", "hub_sites WHERE status = 'verified'"),
            ("decide_namespace", "hub_claims WHERE status = 'approved'"),
            ("set_publisher_type", "hub_namespaces WHERE publisher_type = 'verified'"),
            ("review_version", "hub_reviews"),
            ("recall_version", "hub_yanks"),
            ("delete_version", "hub_deletions"),
        )
    ),
)


def inventory(cases: Sequence[Case]) -> dict[str, Case]:
    indexed: dict[str, Case] = {}
    for case in cases:
        name, call = case.name, case.call
        assert name not in indexed, f"duplicate effect case {name}"
        assert name == call.name == OPERATIONS[call.route], f"wrong effect case {name}"
        assert getattr(Client, name) is call.method, name
        assert ROUTES[call.route].registry == case.registry, name
        assert case.events or case.count or name == "test_version", name
        indexed[name] = case
    missing = set(OPERATIONS.values()) - indexed.keys()
    assert not missing, f"unexercised operations {sorted(missing)}"
    assert len(indexed) == len(CALLS) == len(OPERATIONS)
    return indexed


@dataclass(frozen=True)
class Observation:
    point: str
    committed: bool
    fenced: bool
    counts: tuple[int, ...] | None
    expected: tuple[int, ...]
    hashes: tuple[str, ...] = field(default=(), repr=False)
    backend: str = "sqlite"
    cut: bool = False


def check_cut(point: str, hits: Sequence[Observation], *, backend: str = "sqlite") -> None:
    assert point in (BEFORE, SENT, AFTER)
    assert len(hits) == 1, f"expected one {point} interruption, got {len(hits)}"
    hit = hits[0]
    assert hit.point == point and hit.committed == (point != BEFORE), hit
    assert hit.backend == backend and backend in ("sqlite", "postgres", "pooler")
    assert not hit.fenced and any(hit.expected), hit
    assert hit.cut == (point == SENT)
    if point == SENT:
        assert backend in ("postgres", "pooler") and hit.counts is None, hit
    elif point == BEFORE and backend != "sqlite":
        assert hit.counts is None, hit
    else:
        assert hit.counts == hit.expected, hit


@dataclass(frozen=True)
class Result:
    """A started trial gets a hit only after the retry, read-back and chain checks pass."""

    name: str
    route: tuple[str, str]
    point: str
    hit: Observation | None


def problems(
    results: Sequence[Result], *, backend: str = "sqlite", points: tuple[str, ...] = (BEFORE, AFTER)
) -> dict[tuple[str, str], str]:
    """An absent, duplicated or inconclusive observation gives no credit to that cell."""
    expected = {(name, point) for name in OPERATIONS.values() for point in points}
    seen: set[tuple[str, str]] = set()
    errors = {}
    for result in results:
        cell = result.name, result.point
        if cell not in expected:
            errors[cell] = "unexpected"
        elif cell in seen:
            errors[cell] = "duplicate"
        elif result.hit is None:
            errors[cell] = "inconclusive"
        elif OPERATIONS.get(result.route) != result.name:
            errors[cell] = "wrong route"
        else:
            try:
                check_cut(result.point, [result.hit], backend=backend)
            except AssertionError:
                errors[cell] = "inconclusive"
        seen.add(cell)
    errors.update(dict.fromkeys(expected - seen, "unexercised"))
    return errors


def _row(write: Insert | Update) -> dict[str, Any]:
    """Names and values set by one write, excluding the old values of a compare-and-set."""
    columns = (*write.key, *write.columns) if isinstance(write, Update) else write.columns
    (row,) = write.rows
    return dict(zip(columns, row[: len(columns)], strict=True))


def selected(case: Case, writes: Writes, secret: bytes) -> bool:
    """Match a scoped final guard *and* its siblings, including the staged chain insert."""
    if writes.guard is None:
        return False
    items = writes.writes
    guard = items[writes.guard]
    if guard.table != case.keys or not isinstance(guard, Insert | Update):
        return False
    if len(guard.rows) != 1 or guard.count != 1:
        return False
    row = _row(guard)
    if isinstance(guard, Insert):
        if row.get("route") != case.call.operation:
            return False
    elif case.call.operation not in guard.where_params:
        return False
    if row["key_hash"] != key_hash(secret, row["org"], row["principal"], KEY):
        return False
    final = case.part != 0
    if (row.get("state"), row.get("status")) != (
        ("committed", case.call.status) if final else ("reserved", None)
    ):
        return False
    siblings = [w for w in items if w is not guard]
    # Only actual usage may survive a lost guard.
    if any(w.when != GUARD and w.table != "usage_ledger" for w in siblings):
        return False
    changes = {w.table: w for w in siblings}
    events = tuple(
        fields["event"] for w in siblings if w.table == case.chain for _, _, fields in w.pinned()
    )
    if events != case.events:
        return False
    if case.count:
        business = changes.get(case.count.split()[0])
        if business is None or business.count < 1:
            return False
        if case.name == "advance_job" and not (
            isinstance(business, Update)
            and {"lines", "done", "latencies"} <= set(business.columns)
            and _row(business)["done"] == 1
        ):
            return False
    if case.part is not None:
        part = changes.get(case.children)
        if not isinstance(part, Update):
            return False
        child = _row(part)
        if (child["part"], child["state"]) != (case.part, "committed"):
            return False
        if any(child[k] != row[k] for k in ("org", "principal", "key_hash")):
            return False
    if not case.events and not case.count:
        # A measured version's aggregate or a deliberate no-op, never a reservation.
        return not siblings and bool(row.get("ids"))
    return True


class CutReply(Exception):
    """Interrupt the app request without cancelling TestClient's entire AnyIO portal."""


@contextmanager
def interrupt(
    session: type[Session],
    case: Case,
    point: str,
    secret: bytes,
    *,
    backend: str = "sqlite",
    target: str | None = None,
) -> Iterator[list[Observation]]:
    """Install the fail point inside the one matching commit_with, on its own context.

    SQLite runs the statements first. A before-cut rolls those statements back.
    Postgres sends the guarded statement and COMMIT together, so the
    before-cut precedes both, and only the after-cut can have counts.
    """
    original = session.commit_with
    hits: list[Observation] = []
    seen: list[tuple[str, ...]] = []
    saves: list[Write] = []

    def guarded(
        db: Session, inserts: Sequence[Write] | Writes, returning: str
    ) -> list[dict[str, Any]]:
        plan, _ = db._planned(inserts, returning)
        if plan.guard is not None:
            seen.append(
                tuple(w.table for w in plan.writes)
                + tuple(
                    fields["event"]
                    for w in plan.writes
                    if w.table == case.chain
                    for _, _, fields in w.pinned()
                )
            )
        if not selected(case, plan, secret):
            return original(db, inserts, returning)
        if case.name == "advance_job" and point == BEFORE:
            (save,) = [change for change in plan.writes if change.table == "store_jobs"]
            saves.append(save)
        if hits:
            # A local step resubmits the exact progress after the known rollback.
            assert len(saves) == 2 and saves[1] == saves[0], case.name
            rows = original(db, inserts, returning)
            assert db.committed and not db.fenced
            assert db.counts == [change.count for change in plan.writes]
            return rows

        def stop(name: str, context: Mapping[str, Any]) -> None:
            assert db.kind == ("sqlite" if backend == "sqlite" else "postgres")
            assert db.commit_started == (name != BEFORE)
            counts = None if db.counts is None else tuple(db.counts)
            expected = tuple(w.count for w in plan.writes)
            hashes = tuple(
                fields["hash"]
                for w in plan.writes
                if w.table == case.chain
                for _, _, fields in w.pinned()
            )
            hits.append(
                Observation(name, db.committed, db.fenced, counts, expected, hashes, backend)
            )
            if name == SENT:
                from tests.test_record_write import cut

                assert target and isinstance(db, PostgresSession) and context["session"] is db
                assert not db.committed and not db.cut and counts is None
                # Have an independent connection see this exact transaction commit.
                # Lose the reply, then let the unmodified driver settle the outcome.
                cut(completed=True, url=target)(name, context)
                return
            if case.name == "advance_job" and name == BEFORE:
                # The local slice can retry its save after a *known* rollback. A killed
                # worker's payment marker is a different protocol requiring consent.
                raise StoreBusy("statement")
            raise CutReply(name)

        with failpoints.install({point: stop}):
            result = original(db, inserts, returning)
        if point == SENT:
            assert isinstance(db, PostgresSession)
            (hit,) = hits
            assert db.counts is None and db.cut and db.committed and not db.fenced
            hits[0] = replace(hit, cut=db.cut, committed=db.committed, fenced=db.fenced)
        return result

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(session, "commit_with", guarded)
        yield hits
    assert hits, f"missed effect cut for {case.name} at {point} {seen}"
    check_cut(point, hits, backend=backend)
    if case.name == "advance_job" and point == BEFORE:
        assert len(saves) == 2
