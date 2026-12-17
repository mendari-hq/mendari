# SPDX-License-Identifier: Apache-2.0
"""Statistics and monitoring: counts, rates and summaries read from decisions and their
ratings, never an input."""

from __future__ import annotations

import re
import statistics
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from mendari.core import clock, slo
from mendari.core.audit._base import _Base, _record, _scope
from mendari.core.audit._decisions import _REFUSED
from mendari.core.audit._schema import MONITOR_KEPT_DAYS
from mendari.core.spec import Outcome

# What the validation summary looks for in a record's reasons: a decision held in shadow, and one
# that would have been automated but for a hold.
_SHADOW = ("shadow mode:", "shadow pilot:")
_ON_HOLD = "automation is on hold:"
# Where a text can hold a phrase it does not write out: an escape of a character of a phrase
# (each is ASCII from the space to `z`), or one of a character that `str` writes, in a reason
# that is not text, as an escape ending in `a` (`\x9a`, `\u200a`), which `utomation` may follow.
# Such a character the text holds as itself is not ASCII. The store writes canonical JSON in
# ASCII, which escapes no character of a phrase: an ASCII text with no phrase and no such escape
# holds no reason the summary counts, and is not parsed.
_ESCAPED = re.compile(r"\\u(?:00[2-7]|[0-9a-fA-F]{3}[aA])")


def _reasons(text: Any) -> list[str]:
    """A record's reasons, as the summary reads them: none for a record that is not a JSON
    object, or whose text cannot hold a phrase it looks for."""
    if (
        isinstance(text, str)
        and text.isascii()
        and not any(phrase in text for phrase in (*_SHADOW, _ON_HOLD))
        and not _ESCAPED.search(text)
    ):
        return []
    try:
        parsed = _record(text)
    except (TypeError, ValueError):
        return []
    found = parsed.get("reasons") if isinstance(parsed, dict) else None
    return [str(reason) for reason in found] if isinstance(found, list) else []


# The runs of the audit chain's own jobs the service levels report (`system_runs`).
_CHAIN_JOBS = {"audit.verify": "verified", "checkpoint": "checkpointed"}


class _Statistics(_Base):
    def decision_rows(
        self, agent_id: str, since: str, version: str | None = None
    ) -> list[dict[str, Any]]:
        """Each decision of an agent since a time (ISO), of one version if given, for monitoring:
        when, the outcome, the primary confidence, whether its input was refused, whether it
        awaits review, what a person or a downstream system said, and the cost."""
        scope, scoped = _scope()
        versions = ("AND d.agent_version = ? ", (version,)) if version is not None else ("", ())
        with self._db.session(exclusive=False) as db:
            return db.all(
                "SELECT d.id, d.created_at, d.outcome, d.confidence, d.recommendation, "
                "d.final_label, d.observed_label, d.human_override, d.cost_usd, "
                f"{_REFUSED} AS refused, "
                "d.review_status, d.latency_ms, d.provider_errors, "
                "(SELECT COUNT(*) FROM feedback f WHERE f.decision_id = d.id "
                "AND f.superseded_by IS NULL AND f.rating = 'down') AS rated_wrong "
                f"FROM decisions d WHERE {scope} AND d.agent_id = ? AND d.created_at >= ? "
                f"{versions[0]}ORDER BY d.created_at",
                (*scoped, agent_id, since, *versions[1]),
            )

    def organizations_since(self, since: str) -> list[str]:
        """Every organization that made a decision since a time (ISO): the monitor's schedule
        runs once for each (LP-21f). Deployment-wide: an operator's read, never an
        organization's route's."""
        with self._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT DISTINCT org FROM decisions WHERE created_at >= ? ORDER BY 1", (since,)
            )
        return [str(row["org"]) for row in rows]

    def decision_versions(self, agent_id: str, since: str) -> dict[str, int]:
        """How many decisions each version of an agent made since a time (ISO), for monitoring,
        which compares one version's with its benchmark and counts the others apart."""
        scope, scoped = _scope()
        with self._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT d.agent_version, COUNT(*) AS n FROM decisions d "
                f"WHERE {scope} AND d.agent_id = ? AND d.created_at >= ? GROUP BY d.agent_version",
                (*scoped, agent_id, since),
            )
        return {str(row["agent_version"]): int(row["n"]) for row in rows}

    def pending_by_agent(self) -> list[dict[str, Any]]:
        """Pending review counts grouped by agent for the current organization (aggregate counts
        only, never inputs or PHI), ordered with stat items first."""
        scope, scoped = _scope()
        with self._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT d.agent_id, "
                "COUNT(*) AS pending, "
                "SUM(CASE WHEN d.priority = 'stat' THEN 1 ELSE 0 END) AS stat, "
                "SUM(CASE WHEN d.priority = 'asap' THEN 1 ELSE 0 END) AS asap, "
                "SUM(CASE WHEN d.priority = 'urgent' THEN 1 ELSE 0 END) AS urgent "
                "FROM decisions d "
                f"WHERE {scope} AND d.review_status = 'pending' "
                "GROUP BY d.agent_id "
                "ORDER BY stat DESC, asap DESC, urgent DESC, pending DESC, d.agent_id ASC",
                scoped,
            )
        return [
            {
                "agent_id": str(row["agent_id"]),
                "pending": int(row["pending"] or 0),
                "stat": int(row["stat"] or 0),
                "asap": int(row["asap"] or 0),
                "urgent": int(row["urgent"] or 0),
            }
            for row in rows
        ]

    def validation_summary(self, agent_id: str, *, days: int = 30) -> dict[str, Any]:
        """Aggregate clinical and operational summary for `agent_id` over the last `days` calendar
        days (zero PHI: reads only counts, outcomes, label codes, latencies, and policy reasons)."""
        scope, scoped = _scope()
        cutoff = (clock.utc_now() - timedelta(days=days)).isoformat(timespec="milliseconds")
        params = (*scoped, agent_id, cutoff)
        with self._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT outcome, priority, recommendation, final_label, observed_label, "
                "human_override, review_status, latency_ms, cost_usd, record "
                "FROM decisions d "
                f"WHERE {scope} AND d.agent_id = ? AND d.created_at >= ?",
                params,
            )
            ratings = db.all(
                "SELECT f.rating, d.outcome FROM feedback f "
                "JOIN decisions d ON d.id = f.decision_id "
                f"WHERE f.superseded_by IS NULL AND {scope} AND d.agent_id = ? "
                "AND d.created_at >= ?",
                params,
            )
        outcomes = {outcome.value: 0 for outcome in Outcome}
        shadow_decisions = 0
        would_automate = 0
        stat_cases = 0
        reviewed = 0
        overrides = 0
        labelled = 0
        agreed = 0
        auto_labelled = 0
        auto_contradicted = 0
        clusters: dict[tuple[str, str], int] = {}
        latencies: list[float] = []
        costs: list[float | None] = []
        for row in rows:
            out = str(row["outcome"])
            if out in outcomes:
                outcomes[out] += 1
            if row["priority"] == "stat":
                stat_cases += 1
            latencies.append(float(row["latency_ms"]))
            costs.append(row["cost_usd"])
            reasons = _reasons(row["record"])
            held_shadow = any(_SHADOW[0] in r or _SHADOW[1] in r for r in reasons)
            if held_shadow:
                shadow_decisions += 1
            if out == Outcome.AUTO.value or any(_ON_HOLD in r for r in reasons):
                would_automate += 1
            if row["human_override"] is not None:
                reviewed += 1
                if row["human_override"]:
                    overrides += 1
                    rec = str(row["recommendation"])
                    chosen = str(row["final_label"] or "")
                    if chosen:
                        clusters[(rec, chosen)] = clusters.get((rec, chosen), 0) + 1
            truth = truth_label(row)
            if truth and row["recommendation"]:
                labelled += 1
                if truth == row["recommendation"]:
                    agreed += 1
            if truth and out == Outcome.AUTO.value:
                auto_labelled += 1  # an automated decision whose outcome someone recorded
                if truth != row["recommendation"]:
                    auto_contradicted += 1  # and that outcome says it was wrong
        latencies.sort()
        down_on_auto = sum(
            r["rating"] == "down" and r["outcome"] == Outcome.AUTO.value for r in ratings
        )
        # Whether anyone looked at an automated decision at all: its current ratings, up or down.
        auto_rated = sum(r["outcome"] == Outcome.AUTO.value for r in ratings)
        top_clusters = [
            {
                "recommended": rec,
                "chosen": chosen,
                "count": count,
                "share": round(count / overrides, 4) if overrides else 0.0,
            }
            for (rec, chosen), count in sorted(
                clusters.items(), key=lambda kv: (-kv[1], kv[0][0], kv[0][1])
            )[:10]
        ]
        return {
            "window_days": days,
            "total": len(rows),
            "outcomes": outcomes,
            "shadow_decisions": shadow_decisions,
            "would_automate": would_automate,
            "stat_cases": stat_cases,
            "pending_reviews": sum(r["review_status"] == "pending" for r in rows),
            "reviewed": reviewed,
            "overrides": overrides,
            "labelled": labelled,
            "agreed": agreed,
            "down_on_auto": down_on_auto,
            "auto_rated": auto_rated,
            "auto_labelled": auto_labelled,
            "auto_contradicted": auto_contradicted,
            "p95_latency_ms": _percentile(latencies, 95),
            "cost_per_decision_usd": (
                None
                if not costs or any(c is None for c in costs)
                else sum(c for c in costs if c is not None) / len(costs)
            ),
            "override_clusters": top_clusters,
        }

    def daily_service_levels(
        self, days: int = slo.DEFAULT_DAYS, *, status_org: str | None = None
    ) -> dict[str, Any]:
        """How each of the last `days` local days went (1 to `slo.MAX_DAYS`), and the review
        backlog and the audit chain's continuity as they stand: `core/slo.py` says what each
        measure is. The decisions, the backlog and the monitoring are the organization's this
        request acts for (all organizations' on the command line and in open mode); the chain's
        jobs are the deployment's, and its last event is told only with the deployment's
        figures, being a count of every organization's events. Read in one snapshot, from
        existing tables: counts, outcomes, latencies, times and fixed codes, never an input, an
        id or a hash. The deployment's figures leave out `status_org`, the organization the
        status checks decide in (`MENDARI_STATUS_ORG`), whose synthetic decisions wait in
        review for ever, and name it under `excluded`; asked for, it has its own figures."""
        slo.checked_days(days)
        scope, scoped = _scope()
        organization = bool(scoped)
        excluded: list[str] = []
        if not organization and status_org is not None:
            excluded.append(status_org)
            scope, scoped = "(d.org IS NULL OR d.org <> ?)", (status_org,)
        zone, now = clock.zone(), clock.utc_now()
        today = now.astimezone(zone).date()
        window = slo.local_days(today, days, zone)
        monitored_from = (today - timedelta(days=MONITOR_KEPT_DAYS)).isoformat()
        # Each decision joined to the day it was made: an indexed range of `created_at` a day.
        bounds = [value for day in window for value in (day.date, day.start, day.end)]
        made = (
            f"FROM (VALUES {', '.join('(?, ?, ?)' for _ in window)}) AS w "
            "JOIN decisions d ON d.created_at >= w.column2 AND d.created_at < w.column3 "
            f"WHERE {scope}"
        )
        # Each percentile, the latency at its rank in the day's decisions in ascending order.
        at_ranks = ", ".join(
            f"MAX(CASE WHEN r = {slo.rank_sql(pct, 'n')} THEN latency END) AS p{pct}"
            for pct in slo.PERCENTILES
        )
        with self._db.snapshot() as db:
            counts = db.all(
                "SELECT w.column1 AS day, d.outcome AS outcome, COUNT(*) AS decisions, "
                "SUM(CASE WHEN COALESCE(d.provider_errors, 0) = 0 THEN 1 ELSE 0 END) "
                f"AS available {made} GROUP BY w.column1, d.outcome",
                (*bounds, *scoped),
            )
            percentiles = db.all(
                f"SELECT day, {at_ranks} FROM (SELECT w.column1 AS day, "
                "d.latency_ms AS latency, "
                "ROW_NUMBER() OVER (PARTITION BY w.column1 ORDER BY d.latency_ms) AS r, "
                f"COUNT(*) OVER (PARTITION BY w.column1) AS n {made}) AS ranked GROUP BY day",
                (*bounds, *scoped),
            )
            backlog = db.one(
                "SELECT COUNT(*) AS pending, MIN(d.created_at) AS oldest FROM decisions d "
                f"WHERE {scope} AND d.review_status = 'pending'",
                scoped,
            )
            monitored = db.all(
                "SELECT d.day AS day, COUNT(*) AS listed, COUNT(d.done_at) AS done "
                f"FROM monitor_days d WHERE {scope} AND d.day >= ? AND d.day <= ? "
                "GROUP BY d.day",
                (*scoped, max(window[0].date, monitored_from), window[-1].date),
            )
            runs = db.all(
                "SELECT job, ran_at, outcome, detail FROM system_runs WHERE job IN (?, ?)",
                tuple(_CHAIN_JOBS),
            )
            checkpoint = db.one(
                "SELECT created_at FROM audit_checkpoints ORDER BY seq DESC LIMIT 1"
            )
            head = (
                None
                if organization
                else db.one("SELECT seq, created_at FROM audit_events ORDER BY seq DESC LIMIT 1")
            )
        assert backlog is not None
        chain: dict[str, Any] = dict.fromkeys(_CHAIN_JOBS.values())
        for run in runs:
            chain[_CHAIN_JOBS[str(run["job"])]] = {
                "ran_at": str(run["ran_at"]),
                "outcome": str(run["outcome"]),
                "detail": run["detail"],
            }
        oldest = backlog["oldest"]
        return {
            "generated_at": now.isoformat(timespec="milliseconds"),
            "zone": zone.key,
            "scope": "organization" if organization else "deployment",
            "excluded": excluded,
            "days": days,
            "daily": slo.daily(
                window, counts, percentiles, monitored, monitored_from=monitored_from
            ),
            "review": slo.waiting(
                int(backlog["pending"] or 0), None if oldest is None else str(oldest), now
            ),
            "audit": {
                "head": (
                    None
                    if head is None
                    else {"seq": int(head["seq"]), "at": str(head["created_at"])}
                ),
                **chain,
                "checkpoint_at": None if checkpoint is None else str(checkpoint["created_at"]),
            },
        }

    def stats(self, agent_id: str | None = None) -> dict[str, Any]:
        scope, scoped = _scope()
        agents = ("AND d.agent_id = ?", (agent_id,)) if agent_id else ("", ())
        params = (*scoped, *agents[1])
        with self._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT outcome, recommendation, final_label, observed_label, human_override, "
                f"review_status, latency_ms, cost_usd, created_at FROM decisions d "
                f"WHERE {scope} {agents[0]}",
                params,
            )
            # Each person's current rating: a changed rating counts once, as its latest value.
            ratings = db.all(
                "SELECT f.rating, f.expected_label, d.outcome FROM feedback f "
                "JOIN decisions d ON d.id = f.decision_id "
                f"WHERE f.superseded_by IS NULL AND {scope} {agents[0]}",
                params,
            )
        total = len(rows)
        outcomes = {outcome.value: 0 for outcome in Outcome}
        for row in rows:
            outcomes[row["outcome"]] += 1
        reviewed = [r for r in rows if r["human_override"] is not None]
        labelled = [r for r in rows if truth_label(r) and r["recommendation"]]
        latencies = sorted(r["latency_ms"] for r in rows)
        costs = [r["cost_usd"] for r in rows]
        tz = clock.zone()
        daily: dict[str, dict[str, int]] = {}
        for row in rows:
            # Local calendar days: a decision at 9 PM Eastern counts on that Eastern day. Reviews
            # and labels count on the day of the decision they judge, so any run of days gives the
            # override rate and observed accuracy of the decisions made in it.
            local = clock.local_date(row["created_at"], tz)
            day = daily.setdefault(
                local, {**{o.value: 0 for o in Outcome}, **dict.fromkeys(_DAILY_REVIEWS, 0)}
            )
            day[row["outcome"]] += 1
            if row["human_override"] is not None:
                day["reviewed"] += 1
                day["overridden"] += bool(row["human_override"])
            if truth_label(row) and row["recommendation"]:
                day["labelled"] += 1
                day["agreed"] += truth_label(row) == row["recommendation"]
        return {
            "decisions": total,
            "outcomes": outcomes,
            "pending_reviews": sum(r["review_status"] == "pending" for r in rows),
            "reviews_resolved": len(reviewed),
            "human_override_rate": (
                sum(r["human_override"] for r in reviewed) / len(reviewed) if reviewed else None
            ),
            "observed_accuracy": (
                sum(truth_label(r) == r["recommendation"] for r in labelled) / len(labelled)
                if labelled
                else None
            ),
            "labelled": len(labelled),  # decisions with an outcome or a reviewer's label: its n
            "latency_ms": {
                "p50": _percentile(latencies, 50),
                "p95": _percentile(latencies, 95),
                "mean": statistics.fmean(latencies) if latencies else None,
            },
            "cost_usd": {
                "total": None if any(c is None for c in costs) else sum(costs),
                "per_decision": (
                    None if not costs or any(c is None for c in costs) else sum(costs) / len(costs)
                ),
            },
            "daily": [{"date": day, **counts} for day, counts in sorted(daily.items())],
            "feedback": {
                "up": sum(r["rating"] == "up" for r in ratings),
                "down": sum(r["rating"] == "down" for r in ratings),
                # Thumbs down on an automated decision: the system was confidently wrong.
                "down_on_auto": sum(
                    r["rating"] == "down" and r["outcome"] == Outcome.AUTO.value for r in ratings
                ),
                # A thumbs-down that says what the answer should have been: a ready-made test.
                "down_with_expected": sum(
                    r["rating"] == "down" and r["expected_label"] is not None for r in ratings
                ),
            },
        }


def truth_label(row: Mapping[str, Any]) -> str | None:
    """What a decision's recommendation is measured against: the downstream outcome
    (`observed_label`, what really happened) when one was recorded, else the reviewer's
    `final_label`; None when neither is known."""
    return row.get("observed_label") or row.get("final_label") or None


# Per-day review counts in stats()["daily"]: human_override_rate = overridden / reviewed and
# observed_accuracy = agreed / labelled, over any run of days.
_DAILY_REVIEWS = ("reviewed", "overridden", "labelled", "agreed")


def _percentile(sorted_values: list[float], pct: float) -> float | None:
    if not sorted_values:
        return None
    index = min(len(sorted_values) - 1, round(pct / 100 * (len(sorted_values) - 1)))
    return sorted_values[index]
