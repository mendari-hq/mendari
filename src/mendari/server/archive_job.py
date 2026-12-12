# SPDX-License-Identifier: Apache-2.0
"""One authenticated hosted integration and archive run, sharing a function budget."""

from __future__ import annotations

from typing import Any

from fastapi import Request

from mendari.core import clock
from mendari.core.audit import AuditStore
from mendari.core.db import within
from mendari.core.log import archive_session, runner
from mendari.core.log.archive_store import ArchiveRefused
from mendari.core.log.integrator import Integrator
from mendari.errors import MendariError
from mendari.server.system_routes import scheduled_run
from mendari.settings import LogSettings


def run(
    request: Request,
    store: AuditStore,
    log: LogSettings,
    started: float,
) -> tuple[dict[str, Any], str | None]:
    """Called only after the scheduled route has checked its bearer credential."""
    config = log.archive
    assert config is not None
    until = started + runner.LOG_RUN_S
    integrated: dict[str, Any] = {"signed": False, "leaves": 0, "more": True, "alert": None}
    try:
        tokens = request.headers.getlist("x-vercel-oidc-token")
        if len(tokens) != 1 or clock.monotonic() >= until:
            raise MendariError("missing runtime identity or no time left")
        with archive_session.session(config, tokens[0], until) as archive, within(until):
            archive.bootstrap()
            integrator = Integrator(
                store, log.key, log.next_key, origin=log.origin, anchor=archive.anchor
            )
            # Keep at least half of the engine's remaining budget for publication.
            remaining = max(0.0, until - clock.monotonic())
            integrated, why = runner.run_scheduled(
                store, log, integrator=integrator, budget_s=remaining / 2
            )
            if integrated["alert"]:
                scheduled_run(store, "archive", ok=False, detail="signer")
                return integrated, why
            published = archive.publish(store)
            if clock.monotonic() < until:
                archive_session.project(store, config, archive.committed)
        with store._db.snapshot() as db:
            row = db.one("SELECT MAX(size) AS signed FROM log_heads")
        behind = max(0, int((row or {}).get("signed") or 0) - published.size)
        more = published.more or bool(behind)
        integrated["archive"] = {
            "heads": published.heads,
            "size": published.size,
            "behind": behind,
            "more": more,
        }
        integrated["more"] = integrated["more"] or more
        scheduled_run(
            store,
            "archive",
            ok=True,
            outcome="partial" if more else "ok",
            detail=f"{published.size}:{published.time or 0}:{behind}",
        )
        return integrated, why
    except Exception as error:
        # No credentials, S3 paths, organization names or exception messages enter a response.
        refused = isinstance(error, ArchiveRefused)
        scheduled_run(store, "archive", ok=False, detail="untrusted" if refused else "unavailable")
        integrated["alert"] = "log.untrusted" if refused else runner.FAILED
        integrated["more"] = True
        return integrated, "the independent archive could not be checked or brought up to date"
