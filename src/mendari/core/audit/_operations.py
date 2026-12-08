# SPDX-License-Identifier: Apache-2.0
"""What an operator reads of the deployment itself: alert deliveries and each job's last
run (outside the chain), and the deployment registry (which agent version runs where)."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import Any

from mendari.core import ids
from mendari.core.audit._base import _canonical, _just_after, _now
from mendari.core.audit._chain import _Chain
from mendari.core.audit._schema import (
    MONITOR_KEPT_DAYS,
    MONITOR_REPORTED,
    RUN_JOBS,
    RUN_OUTCOMES,
)
from mendari.core.db import Insert, Read, repeatable


class _Operations(_Chain):
    # -- alert deliveries (mendari.alerts): outside the chain, ids and counts only -------------

    def record_alert(self, delivery: Mapping[str, Any]) -> None:
        """Record one alert sent to the webhook, as `mendari.alerts.deliver` left it."""
        columns = (
            "id", "created_at", "updated_at", "event", "org", "body", "status", "attempts",
            "next_attempt_at", "last_status", "last_error",
        )  # fmt: skip
        with repeatable(), self._db.session(exclusive=False) as db:
            db.all(
                f"INSERT INTO alert_deliveries ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})",
                tuple(delivery[column] for column in columns),
            )

    def alerts_due(self, now: str, limit: int) -> list[dict[str, Any]]:
        """The pending alerts whose next try is due at `now` (ISO), oldest first."""
        with self._db.session(exclusive=False) as db:
            return db.all(
                "SELECT id, event, body, attempts FROM alert_deliveries "
                "WHERE status = 'pending' AND next_attempt_at <= ? "
                "ORDER BY next_attempt_at LIMIT ?",
                (now, limit),
            )

    def update_alert(
        self,
        delivery: str,
        *,
        status: str,
        attempts: int,
        updated_at: str,
        next_attempt_at: str | None,
        last_status: int | None,
        last_error: str | None,
    ) -> None:
        with repeatable(), self._db.session(exclusive=False) as db:
            db.all(
                "UPDATE alert_deliveries SET status = ?, attempts = ?, updated_at = ?, "
                "next_attempt_at = ?, last_status = ?, last_error = ? WHERE id = ?",
                (status, attempts, updated_at, next_attempt_at, last_status, last_error, delivery),
            )

    def alert_deliveries(self, limit: int = 50) -> list[dict[str, Any]]:
        """The newest alerts sent, for the operator (and the tests)."""
        with self._db.session(exclusive=False) as db:
            return db.all(
                "SELECT * FROM alert_deliveries ORDER BY created_at DESC LIMIT ?", (limit,)
            )

    def last_alerts(self) -> dict[str, dict[str, Any] | None]:
        """For the operator's checks: the newest alert sent (`last`) and the newest one the
        webhook took (`delivered`), each as its event, status, when it was last tried, the
        webhook's HTTP status and the fixed error code. Never a body, a URL or a secret. None
        for none."""
        columns = "event, status, updated_at, last_status, last_error"
        with self._db.session(exclusive=False) as db:
            last = db.one(
                f"SELECT {columns} FROM alert_deliveries ORDER BY updated_at DESC LIMIT 1"
            )
            delivered = db.one(
                f"SELECT {columns} FROM alert_deliveries WHERE status = 'delivered' "
                "ORDER BY updated_at DESC LIMIT 1"
            )
        return {"last": last, "delivered": delivered}

    # -- the operator's checks (`server/system.py`): outside the chain, times and codes only ----

    def record_run(self, job: str, outcome: str, detail: str | None = None) -> dict[str, Any]:
        """Record that `job` (one of `RUN_JOBS`) just ran and how it ended (`RUN_OUTCOMES`),
        over its last run: the operator's checks show each job's last run, never a history
        (what must last is in the chain: a purge's summary, a checkpoint). `detail` is a fixed
        code (a verification's reason, a job's step), at most 64 characters."""
        if job not in RUN_JOBS:
            raise ValueError(f"no job named {job!r} (one of {', '.join(RUN_JOBS)})")
        if outcome not in RUN_OUTCOMES:
            raise ValueError(f"a run ends {' or '.join(RUN_OUTCOMES)}")
        if detail is not None and not re.fullmatch(r"[a-z0-9_.:-]{1,64}", detail):
            raise ValueError("a run's detail is a code: lower-case letters, digits, _ . : -")
        run = {"job": job, "ran_at": _now(), "outcome": outcome, "detail": detail}
        with repeatable(), self._db.session(exclusive=False) as db:
            db.all(
                "INSERT INTO system_runs (job, ran_at, outcome, detail) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (job) DO UPDATE SET ran_at = excluded.ran_at, "
                "outcome = excluded.outcome, detail = excluded.detail",
                tuple(run.values()),
            )
        return run

    def runs(self) -> dict[str, dict[str, Any]]:
        """Each job's last recorded run, by job (`record_run`)."""
        with self._db.session(exclusive=False) as db:
            rows = db.all("SELECT job, ran_at, outcome, detail FROM system_runs")
        return {str(row["job"]): dict(row) for row in rows}

    # -- the scheduled monitor's day (ADR-0028): outside the chain, organizations' ids only ------

    def list_monitoring(self, day: str, orgs: Sequence[str]) -> None:
        """List `orgs` as the organizations to monitor on `day` (an ISO date), a row each; a row
        already there is left as it is (claimed, done), so a run lists the day again and only
        an organization new since is added. Days more than `MONITOR_KEPT_DAYS` before `day`,
        and what was said of them, are dropped."""
        kept_from = (date.fromisoformat(day) - timedelta(days=MONITOR_KEPT_DAYS)).isoformat()
        with repeatable(), self._db.session(exclusive=False) as db:
            db.all("DELETE FROM monitor_days WHERE day < ?", (kept_from,))
            db.all(
                "DELETE FROM settings WHERE name LIKE ? AND name < ?",
                (f"{MONITOR_REPORTED}%", f"{MONITOR_REPORTED}{kept_from}"),
            )
            listed = list(orgs)
            for start in range(0, len(listed), 500):
                batch = listed[start : start + 500]
                db.all(
                    "INSERT INTO monitor_days (day, org) VALUES "
                    + ", ".join("(?, ?)" for _ in batch)
                    + " ON CONFLICT (day, org) DO NOTHING",
                    [value for org in batch for value in (day, org)],
                )

    def claim_monitoring(self, day: str, org: str, run: str, *, stale_before: str) -> bool:
        """Claim `org` on `day` for the run `run` before it monitors it: True when this run
        holds it now. It is taken when nobody claimed it, or when its claim was never finished
        and is older than `stale_before` (a run that crashed, or ran out of time), never while
        another run may be at it, nor once it is done. One statement: two runs never both take
        it."""
        with repeatable(), self._db.session(exclusive=False) as db:
            claimed = db.all(
                "UPDATE monitor_days SET claimed_at = ?, claimed_by = ? "
                "WHERE day = ? AND org = ? AND done_at IS NULL "
                "AND (claimed_at IS NULL OR claimed_at < ?) RETURNING org",
                (_now(), run, day, org, stale_before),
            )
        return bool(claimed)

    def finish_monitoring(self, day: str, org: str, run: str) -> None:
        """`org` was monitored on `day` by `run`, which still holds its claim (a claim taken
        again from a run that overran is the later run's to finish)."""
        with repeatable(), self._db.session(exclusive=False) as db:
            db.all(
                "UPDATE monitor_days SET done_at = ? "
                "WHERE day = ? AND org = ? AND claimed_by = ? AND done_at IS NULL",
                (_now(), day, org, run),
            )

    def monitoring_day(self, day: str) -> dict[str, int]:
        """How `day` stands: the organizations `listed`, those `done`, and those `claimed` and
        not done (a run at them now, or one that crashed)."""
        with self._db.session(exclusive=False) as db:
            row = db.one(
                "SELECT COUNT(*) AS listed, COUNT(done_at) AS done, "
                "COUNT(CASE WHEN done_at IS NULL AND claimed_at IS NOT NULL THEN 1 END) "
                "AS claimed FROM monitor_days WHERE day = ?",
                (day,),
            )
        assert row is not None
        return {key: int(row[key] or 0) for key in ("listed", "done", "claimed")}

    def monitoring_left(self, day: str) -> list[str]:
        """The organizations listed on `day` and not monitored, by id."""
        with self._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT org FROM monitor_days WHERE day = ? AND done_at IS NULL ORDER BY org",
                (day,),
            )
        return [str(row["org"]) for row in rows]

    def missed_monitoring(self, before: str) -> tuple[str, list[str], int] | None:
        """The last day before `before` the monitor listed, when it ended with organizations
        not monitored: that day, those organizations, and how many were. None when it ended
        with none left, or there is no such day."""
        with self._db.session(exclusive=False) as db:
            last = db.one("SELECT MAX(day) AS day FROM monitor_days WHERE day < ?", (before,))
            if last is None or last["day"] is None:
                return None
            day = str(last["day"])
            rows = db.all("SELECT org, done_at FROM monitor_days WHERE day = ?", (day,))
        left = sorted(str(row["org"]) for row in rows if row["done_at"] is None)
        if not left:
            return None
        return day, left, len(rows) - len(left)

    def report_missed_monitoring(self, day: str) -> bool:
        """Whether this caller is the one to say what `day` left (the first to ask, once)."""
        with repeatable(), self._db.session(exclusive=False) as db:
            added = db.all(
                "INSERT INTO settings (name, value) VALUES (?, ?) ON CONFLICT (name) DO NOTHING "
                "RETURNING name",
                (MONITOR_REPORTED + day, _now()),
            )
        return bool(added)

    def monitoring_summary(self, today: str) -> dict[str, Any]:
        """For the operator's checks: how `today` stands (None: not listed yet), and how the
        last day before it the monitor listed ended (`ended`: its day, how many organizations
        were listed and how many monitored; None: no such day)."""
        now = self.monitoring_day(today)
        with self._db.session(exclusive=False) as db:
            last = db.one("SELECT MAX(day) AS day FROM monitor_days WHERE day < ?", (today,))
        ended = None
        if last is not None and last["day"] is not None:
            day = str(last["day"])
            standing = self.monitoring_day(day)
            ended = {"day": day, "listed": standing["listed"], "done": standing["done"]}
        return {"today": now if now["listed"] else None, "ended": ended}

    def any_decision(self) -> bool:
        """Whether this deployment has ever made a decision, for any organization: what tells a
        fresh install from one in use (the operator's checks). One indexed read, no count."""
        with self._db.session(exclusive=False) as db:
            return db.one("SELECT id FROM decisions LIMIT 1") is not None

    # -- the deployment registry -----------------------------------------------------------------
    # Which agent version runs where, with which providers, since when: one row each time that
    # changes (not each start, since a serverless platform starts the server many times a day),
    # chained like decisions ("deployment:<id>").

    def record_deployment(
        self,
        *,
        environment: str,
        release: str,
        agent_id: str,
        agent_version: str,
        agent_digest: str,
        providers: Mapping[str, str],
    ) -> dict[str, Any] | None:
        """Records that this agent runs here, unless the latest record for the environment already
        says so (same digest, providers and release). Returns the new record, or None."""
        deployment = {
            "id": ids.token_hex(8),
            "environment": environment,
            "release": release,
            "agent_id": agent_id,
            "agent_version": agent_version,
            "agent_digest": agent_digest,
            "providers": _canonical(dict(providers)),
            "started_at": _now(),
        }
        # The environment's latest record in the opening; the new one with its event in one
        # write sent with its COMMIT (ADR-0038).
        latest = Read(
            "SELECT release, agent_digest, providers FROM deployments "
            "WHERE environment = ? AND agent_id = ? ORDER BY started_at DESC LIMIT 1",
            (environment, agent_id),
        )
        with repeatable(), self._db.session(exclusive=True, reads=[latest]) as db:
            last = db.found[0][0] if db.found[0] else None
            unchanged = ("release", "agent_digest", "providers")
            if last is not None and all(last[k] == deployment[k] for k in unchanged):
                return None
            self._append(db, f"deployment:{deployment['id']}", "deployment.recorded", deployment)
            db.commit_with(
                [Insert("deployments", tuple(deployment), (tuple(deployment.values()),))], ""
            )
        return {**deployment, "providers": dict(providers)}

    def capability_since(self, environment: str, version: str) -> str:
        """When this environment started serving this version of its FHIR CapabilityStatement:
        the time recorded when the version first replaced another one here. A statement's
        `date` must change when its version does, and never go back, so a version served again
        after another one gets a new time. That time is later than the one it replaces even when
        `_now()` is not (the same millisecond, or an instance whose clock is behind).

        The statement is public, so anyone can make this run: the answer is kept per process
        and the version is read in a shared session. Only a changed version takes the exclusive
        one (on Postgres, the chain's lock) and reads again inside it, so concurrent first
        calls record one time."""
        known = self._capability_since.get(environment)
        if known is not None and known[0] == version:
            return known[1]
        latest = (
            "SELECT version, since FROM capability_versions WHERE environment = ? "
            "ORDER BY since DESC LIMIT 1"
        )
        with repeatable(), self._db.session(exclusive=False) as db:
            last = db.one(latest, (environment,))
        if last is None or last["version"] != version:
            # Still exclusive (batch 4): read again in the opening, under the chain's lock, so
            # that two instances switching one environment's version at once never record a
            # time that goes back; the new row sent with its COMMIT.
            reads = [Read(latest, (environment,))]
            with repeatable(), self._db.session(exclusive=True, reads=reads) as db:
                last = db.found[0][0] if db.found[0] else None
                if last is None or last["version"] != version:
                    now = _now() if last is None else max(_now(), _just_after(last["since"]))
                    last = {"version": version, "since": now}
                    row = ((environment, version, now),)
                    columns = ("environment", "version", "since")
                    db.commit_with([Insert("capability_versions", columns, row)], "")
        since = str(last["since"])
        self._capability_since[environment] = (version, since)
        return since

    def deployments(
        self, agent_id: str | None = None, limit: int = 50, *, digest: str | None = None
    ) -> list[dict[str, Any]]:
        """Newest first, of one agent and one build of it if given. Deployments belong to the
        server, so every organization sees them."""
        wheres = [
            (column, value)
            for column, value in (("agent_id", agent_id), ("agent_digest", digest))
            if value
        ]
        where = ("WHERE " + " AND ".join(f"{column} = ?" for column, _ in wheres)) if wheres else ""
        with self._db.session(exclusive=False) as db:
            rows = db.all(
                f"SELECT * FROM deployments {where} ORDER BY started_at DESC LIMIT ?",
                (*(value for _, value in wheres), limit),
            )
        return [{**row, "providers": json.loads(row["providers"])} for row in rows]

    def configuration_started(
        self, agent_id: str, digest: str, providers: Mapping[str, str], limit: int = 500
    ) -> str | None:
        """When this build of an agent started running on these providers (slot -> variant), by
        the deployment records: the oldest of the newest unbroken run of records with this
        digest and these providers, newest first across environments; None without one. A time
        only, for monitoring (which compares decisions made since): never a record."""
        with self._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT agent_digest, providers, started_at FROM deployments WHERE agent_id = ? "
                "ORDER BY started_at DESC LIMIT ?",
                (agent_id, limit),
            )
        started = None
        for row in rows:
            if row["agent_digest"] == digest and json.loads(row["providers"]) == dict(providers):
                started = str(row["started_at"])
            elif started is not None:
                break  # the run before this configuration
        return started
