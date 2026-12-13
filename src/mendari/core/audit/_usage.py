# SPDX-License-Identifier: Apache-2.0
"""The usage ledger (remote calls by day, organization, provider type and purpose) and the
daily counts a deployment's limits read: per provider, organization and principal."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from mendari.core import clock, tenancy
from mendari.core.audit._base import _Base
from mendari.core.audit._schema import USAGE_PURPOSES
from mendari.core.db import Insert, WriteAttempt, repeatable
from mendari.core.db import Session as _Session
from mendari.errors import ProviderError, StoreBusy

if TYPE_CHECKING:
    from mendari.providers.base import Metered


@dataclass(frozen=True)
class Counted:
    """One remote call's count, as it was made before the call (`consume_call`,
    `CallBudget.acquire`): the local day it was counted on, the provider type whose daily
    budget counted it (None: none did), and the organization and metric of the quota that did
    (None: none did). What `give_back_call` takes back."""

    day: str
    provider: str | None = None
    quota: tuple[str, str] | None = None


def usage_totals(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The usage ledger's rows (`AuditStore.usage_ledger`) summed by provider type and purpose:
    calls, priced calls, tokens, and the cost, None (unknown) unless every call was priced."""
    totals: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        total = totals.setdefault(
            (row["provider_type"], row["purpose"]),
            {
                "provider_type": row["provider_type"],
                "purpose": row["purpose"],
                "calls": 0,
                "priced_calls": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cost_usd": 0.0,
            },
        )
        for count in ("calls", "priced_calls", "input_tokens", "output_tokens"):
            total[count] += row[count]
        cost = row["cost_usd"]
        total["cost_usd"] = (
            None if cost is None or total["cost_usd"] is None else (total["cost_usd"] + cost)
        )
    return [totals[key] for key in sorted(totals)]


# A usage ledger row's columns, and how a row of the same day, organization, provider type and
# purpose takes another's counts: each added to its own (`usage_insert`, and a decision's record,
# `core/audit/_write.py`).
USAGE_COLUMNS = (
    "day",
    "org",
    "provider_type",
    "purpose",
    "calls",
    "priced_calls",
    "input_tokens",
    "output_tokens",
    "cost_usd",
)
USAGE_UPSERT = (
    "ON CONFLICT (day, org, provider_type, purpose) DO UPDATE SET "
    "calls = usage_ledger.calls + excluded.calls, "
    "priced_calls = usage_ledger.priced_calls + excluded.priced_calls, "
    "input_tokens = usage_ledger.input_tokens + excluded.input_tokens, "
    "output_tokens = usage_ledger.output_tokens + excluded.output_tokens, "
    "cost_usd = usage_ledger.cost_usd + excluded.cost_usd"
)


def usage_rows(
    org: str, purpose: str, usage: Mapping[str, Metered]
) -> list[tuple[str, str, str, int, int, int, int, float]]:
    """The ledger rows remote calls make (`providers.base.Metered` by provider type), each but
    its day: `org`, provider type, `purpose`, calls, priced calls, input and output tokens and
    cost, by provider type, for the types that made any call."""
    if purpose not in USAGE_PURPOSES:
        raise ValueError(f"a usage purpose is one of {USAGE_PURPOSES}")
    return [
        (
            org,
            provider_type,
            purpose,
            metered.calls,
            metered.priced,
            metered.input_tokens,
            metered.output_tokens,
            metered.cost_usd,
        )
        for provider_type, metered in sorted(usage.items())
        if metered.calls
    ]


def usage_insert(org: str, purpose: str, usage: Mapping[str, Metered]) -> Insert | None:
    """Remote calls (`providers.base.Metered` by provider type) as one write of a list
    (`Session.commit_with`): today's usage ledger rows of `org` and `purpose`, each added to the
    row its day, organization, provider type and purpose already have (`USAGE_UPSERT`); None
    when no call was made."""
    rows = usage_rows(org, purpose, usage)
    if not rows:
        return None
    day = clock.today().isoformat()
    return Insert("usage_ledger", USAGE_COLUMNS, tuple((day, *row) for row in rows), USAGE_UPSERT)


def _count_org(db: _Session, day: str, org: str, metric: str, limit: int) -> int | None:
    """Count one `metric` for `org` on `day` in the caller's transaction: the count it reached,
    or None when the limit was already reached (nothing counted). One statement."""
    row = db.one(
        "INSERT INTO org_usage (day, org, metric, count) VALUES (?, ?, ?, 1) "
        "ON CONFLICT (day, org, metric) DO UPDATE SET count = org_usage.count + 1 "
        "WHERE org_usage.count < ? RETURNING count",
        (day, org, metric, limit),
    )
    if row is None or int(row["count"]) > limit:  # a limit of 0 admits nothing
        return None
    return int(row["count"])


def _count_call(db: _Session, day: str, provider: str, limit: int | None) -> bool:
    """Count one call to `provider` on `day` in the caller's transaction, under `limit` (None:
    no limit): whether it was counted. One statement."""
    cap, params = "", list[Any]([day, provider])
    if limit is not None:
        cap = " WHERE provider_usage.calls < ?"
        params.append(limit)
    row = db.one(
        "INSERT INTO provider_usage (day, provider, calls) VALUES (?, ?, 1) "
        "ON CONFLICT (day, provider) DO UPDATE SET calls = provider_usage.calls + 1"
        f"{cap} RETURNING calls",
        params,
    )
    return limit is None or (row is not None and row["calls"] <= limit)


def _principal_used(db: _Session, principal: str, day: str) -> int:
    """The decisions `principal` asked for on `day` (ISO), read in the caller's session."""
    row = db.one(
        "SELECT count FROM principal_usage WHERE day = ? AND principal = ?", (day, principal)
    )
    return int(row["count"]) if row else 0


def _org_used(db: _Session, org: str, day: str) -> dict[str, int]:
    """What `org` used on `day` (ISO), by metric, read in the caller's session."""
    rows = db.all("SELECT metric, count FROM org_usage WHERE day = ? AND org = ?", (day, org))
    return {row["metric"]: int(row["count"]) for row in rows}


def _calls_on(db: _Session, provider: str, day: str) -> int:
    """The calls counted on `day` (ISO) against `provider`'s daily budget, read in the caller's
    session."""
    row = db.one("SELECT calls FROM provider_usage WHERE day = ? AND provider = ?", (day, provider))
    return int(row["calls"]) if row else 0


class _Usage(_Base):
    def add_usage(
        self, purpose: str, usage: Mapping[str, Metered], *, _attempt: WriteAttempt | None = None
    ) -> None:
        """Add remote calls to today's usage ledger, for the organization this request acts for,
        in a session of their own, outside the chain: what a decision used that could not be
        recorded (ADR-0029, `Decision.decide`). A decision recorded writes its own in its record's
        transaction (`record`).

        Its upsert is sent with its `COMMIT` in one round trip (ADR-0038, D3: invariant W's (d)):
        no client, however stalled, holds the row a decision's record upserts under the chain's
        lock, which then waits at most for the server to run the statements in flight on it. A
        trip cut before its answer is looked up by the transaction's id its opening read, never
        sent again blindly, so the calls are counted once: committed, it is kept; aborted,
        `StoreBusy` (nothing kept, the calls unkept to its caller)."""
        if not any(metered.calls for metered in usage.values()):
            return
        org = tenancy.current() or tenancy.DEFAULT_ORG
        with repeatable(), self._db.session(exclusive=False, counter=True, reads=()) as db:
            if _attempt is not None:
                _attempt.writer = db
            insert = usage_insert(org, purpose, usage)
            try:
                db.commit_with([] if insert is None else [insert], "")
            except StoreBusy:
                # This upsert is unconditional. The database's confirmation
                # stands even if the caller ran out of time after COMMIT.
                if not db.committed:
                    raise

    def usage_ledger(
        self, org: str | None = None, *, since: str | None = None, until: str | None = None
    ) -> list[dict[str, Any]]:
        """The usage ledger (LP-21g): remote calls by day, organization, provider type and
        purpose (`USAGE_PURPOSES`), of `org` if given (None: every organization), from `since`
        to `until` (local calendar days, ISO dates, both included). Each row has its calls, the
        calls that were priced, their tokens, and `cost_usd`: the cost, or None (unknown)
        unless every call was priced, never a partial sum."""
        where, params = ["1 = 1"], []
        for clause, value in (("org = ?", org), ("day >= ?", since), ("day <= ?", until)):
            if value is not None:
                where.append(clause)
                params.append(value)
        with self._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT day, org, provider_type, purpose, calls, priced_calls, input_tokens, "
                f"output_tokens, cost_usd FROM usage_ledger WHERE {' AND '.join(where)} "
                "ORDER BY day, org, provider_type, purpose",
                tuple(params),
            )
        return [
            {
                **{key: value for key, value in row.items() if key != "cost_usd"},
                "cost_usd": row["cost_usd"] if row["priced_calls"] == row["calls"] else None,
            }
            for row in rows
        ]

    def consume(self, provider: str, *, daily_limit: int | None) -> None:
        """Count one call to a metered provider against the deployment's daily budget alone
        (`consume_call`); raise `budget_exhausted` past the daily limit (None: count without a
        limit). Days are local calendar days (`core.clock`)."""
        self.consume_call(provider, budget=True, daily_limit=daily_limit)

    def consume_call(
        self,
        provider: str,
        *,
        budget: bool,
        daily_limit: int | None = None,
        quota: tuple[str, str, int] | None = None,
        day: str | None = None,
    ) -> int | None:
        """Count one remote call before it is made, against its organization's daily quota
        (`quota`: the organization, the metric, its limit) and, with `budget`, the deployment's
        daily budget for its provider type (`daily_limit`; None counts without a limit), in one
        transaction (ADR-0029): both are counted, or neither. Raises `quota_exhausted` or
        `budget_exhausted` with nothing counted, and `StoreBusy` likewise. Returns the count the
        organization reached, None without a quota. Each count is one statement, so instances
        never count past a limit together. `day` is the local day to count on (None: today),
        for a caller that keeps what it counted (`Counted`)."""
        if quota is not None and quota[2] < 1:  # admits nothing, and writes nothing
            raise ProviderError("quota_exhausted", f"this organization's daily {quota[1]} quota")
        if budget and daily_limit is not None and daily_limit < 1:
            raise ProviderError("budget_exhausted", f"daily {provider} limit of {daily_limit}")
        if not budget and quota is None:
            return None
        day = day or clock.today().isoformat()
        reached = None
        with repeatable(), self._db.atomic() as db:
            if quota is not None:
                org, metric, limit = quota
                reached = _count_org(db, day, org, metric, limit)
                if reached is None:
                    raise ProviderError(
                        "quota_exhausted", f"this organization's daily {metric} quota"
                    )
            if budget and not _count_call(db, day, provider, daily_limit):
                # Raised in the transaction: the organization's count is undone with it.
                raise ProviderError("budget_exhausted", f"daily {provider} limit of {daily_limit}")
        return reached

    def give_back_call(self, counted: Counted) -> None:
        """Take one remote call's count back, as it was made (`counted`): from its
        organization's quota and from the deployment's daily budget, in one transaction, both
        or neither, on the day it was counted, and never below nothing. For a call that was
        counted, as every call is before it is sent, and then never answered: the work it was
        for gave it up at this deployment's own model account's rate limit and makes it again
        later, counted then (an evaluation job's slice, `evals/store_jobs.py`; re-check 5,
        R5-4). Counted twice, such a call spent the day's budget and the quota on nothing."""
        if counted.provider is None and counted.quota is None:
            return
        with repeatable(), self._db.atomic() as db:
            if counted.quota is not None:
                org, metric = counted.quota
                db.all(
                    "UPDATE org_usage SET count = count - 1 "
                    "WHERE day = ? AND org = ? AND metric = ? AND count > 0",
                    (counted.day, org, metric),
                )
            if counted.provider is not None:
                db.all(
                    "UPDATE provider_usage SET calls = calls - 1 "
                    "WHERE day = ? AND provider = ? AND calls > 0",
                    (counted.day, counted.provider),
                )

    def consume_org(self, org: str, metric: str, *, daily_limit: int) -> int | None:
        """Count one `metric` (decisions, or a provider type's calls) for `org` today; the count
        it reached, or None when the organization's daily limit was already reached (nothing
        counted). One statement, so instances never count past the limit together."""
        if daily_limit < 1:  # admits nothing, and writes nothing (the INSERT would count one)
            return None
        with repeatable(), self._db.session(exclusive=False, counter=True) as db:
            return _count_org(db, clock.today().isoformat(), org, metric, daily_limit)

    def consume_principal(self, principal: str, *, daily_limit: int, cost: int = 1) -> int | None:
        """Count `cost` decisions for `principal` (its opaque id, `Principal.id`) today, all or
        none: the count it reached, or None when they would pass its daily cap (nothing is
        counted, nor written). One statement, as `consume_org`: instances never count past the
        cap together. Not part of the audit chain."""
        if cost < 1:
            raise ValueError("cost must be at least 1")
        if cost > daily_limit:  # a cap of 0 admits nothing, and writes nothing
            return None
        with repeatable(), self._db.session(exclusive=False, counter=True) as db:
            row = db.one(
                "INSERT INTO principal_usage (day, principal, count) VALUES (?, ?, ?) "
                "ON CONFLICT (day, principal) DO UPDATE SET count = principal_usage.count + ? "
                "WHERE principal_usage.count + ? <= ? RETURNING count",
                (clock.today().isoformat(), principal, cost, cost, cost, daily_limit),
            )
        return None if row is None else int(row["count"])

    def principal_usage(self, principal: str) -> int:
        """The decisions `principal` asked for today."""
        with self._db.session(exclusive=False) as db:
            return _principal_used(db, principal, clock.today().isoformat())

    def org_usage(self, org: str) -> dict[str, int]:
        """What `org` has used today, by metric."""
        with self._db.session(exclusive=False) as db:
            return _org_used(db, org, clock.today().isoformat())

    # -- rate limits: `RateBuckets` (`core/rate_buckets.py`) ---------------------------------

    def usage(self, provider: str) -> int:
        with self._db.session(exclusive=False) as db:
            return _calls_on(db, provider, clock.today().isoformat())
