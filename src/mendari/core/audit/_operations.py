# SPDX-License-Identifier: Apache-2.0
"""What an operator reads of the deployment itself: alert deliveries and each job's last
run (outside the chain), and the deployment registry (which agent version runs where)."""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Mapping
from typing import Any

from mendari.core.audit._base import _canonical, _just_after, _now
from mendari.core.audit._chain import _Chain
from mendari.core.audit._schema import RUN_JOBS, RUN_OUTCOMES


class _Operations(_Chain):
    # -- alert deliveries (mendari.alerts): outside the chain, ids and counts only -------------

    def record_alert(self, delivery: Mapping[str, Any]) -> None:
        """Record one alert sent to the webhook, as `mendari.alerts.deliver` left it."""
        columns = (
            "id", "created_at", "updated_at", "event", "org", "body", "status", "attempts",
            "next_attempt_at", "last_status", "last_error",
        )  # fmt: skip
        with self._db.session(exclusive=False) as db:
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
        with self._db.session(exclusive=False) as db:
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
        with self._db.session(exclusive=False) as db:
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
            "id": secrets.token_hex(8),
            "environment": environment,
            "release": release,
            "agent_id": agent_id,
            "agent_version": agent_version,
            "agent_digest": agent_digest,
            "providers": _canonical(dict(providers)),
            "started_at": _now(),
        }
        with self._db.session(exclusive=True) as db:
            last = db.one(
                "SELECT release, agent_digest, providers FROM deployments "
                "WHERE environment = ? AND agent_id = ? ORDER BY started_at DESC LIMIT 1",
                (environment, agent_id),
            )
            unchanged = ("release", "agent_digest", "providers")
            if last is not None and all(last[k] == deployment[k] for k in unchanged):
                return None
            db.all(
                "INSERT INTO deployments (id, environment, release, agent_id, agent_version, "
                "agent_digest, providers, started_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                tuple(deployment.values()),
            )
            self._append(db, f"deployment:{deployment['id']}", "deployment.recorded", deployment)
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
        with self._db.session(exclusive=False) as db:
            last = db.one(latest, (environment,))
        if last is None or last["version"] != version:
            with self._db.session(exclusive=True) as db:
                last = db.one(latest, (environment,))
                if last is None or last["version"] != version:
                    now = _now() if last is None else max(_now(), _just_after(last["since"]))
                    last = {"version": version, "since": now}
                    db.all(
                        "INSERT INTO capability_versions (environment, version, since) "
                        "VALUES (?, ?, ?)",
                        (environment, version, last["since"]),
                    )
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
