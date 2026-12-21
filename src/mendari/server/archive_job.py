# SPDX-License-Identifier: Apache-2.0
"""One authenticated hosted integration and archive run, sharing a function budget."""

from __future__ import annotations

from contextlib import suppress
from typing import Any

from fastapi import Request

from mendari.core import clock
from mendari.core.audit import AuditStore
from mendari.core.db import within
from mendari.core.log import archive_session, runner
from mendari.core.log.archive_checks import now_ms
from mendari.core.log.archive_store import ArchiveRefused
from mendari.core.log.hosted import Unchecked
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
    # Leave time to persist the confirmed position and the job outcome.
    until = started + runner.LOG_RUN_S - min(5.0, runner.LOG_RUN_S / 10)
    integrated: dict[str, Any] = {"signed": False, "leaves": 0, "more": True, "alert": None}
    why: str | None = None
    try:
        tokens = request.headers.getlist("x-vercel-oidc-token")
        if len(tokens) != 1 or clock.monotonic() >= until:
            raise MendariError("missing runtime identity or no time left")
        with archive_session.session(config, tokens[0], until, store) as archive, within(until):
            archive.bootstrap()
            prior = archive.publish(store) if archive.awaiting_publication(store) else None
            remaining = max(0.0, until - clock.monotonic())
            if prior is not None and (prior.more or not remaining):
                # Starting more signatures would add work to an export still behind.
                published = prior
                heads = prior.heads
            else:
                integrator = Integrator(
                    store, log.key, log.next_key, origin=log.origin, anchor=archive.anchor
                )
                # Keep at least half of the remaining budget for new publication.
                # `Unchecked`: another run published since this one looked. The publication below
                # then checks what it left, and the answer stays `more`: the next run signs.
                with suppress(Unchecked):
                    integrated, why = runner.run_scheduled(
                        store, log, integrator=integrator, budget_s=remaining / 2
                    )
                if integrated["alert"]:
                    scheduled_run(store, "archive", ok=False, detail="signer")
                    return integrated, why
                published = archive.publish(store)
                heads = published.heads + (prior.heads if prior else 0)
            if clock.monotonic() < until:
                archive_session.project(store, config, archive.committed)
            # Last, with the time left: the next slice of the check of the whole history.
            checks = archive.checks
            if clock.monotonic() < until:
                checks = archive.check(store)
        with store._db.snapshot() as db:
            row = db.one("SELECT MAX(size) AS signed FROM log_heads")
        behind = max(0, int((row or {}).get("signed") or 0) - published.size)
        more = published.more or bool(behind)
        full = checks.full
        age = 0 if full is None else full.age_s(now_ms())
        integrated["archive"] = {
            "heads": heads,
            "size": published.size,
            "behind": behind,
            "more": more,
            "full_check": None if full is None else {"size": full.size, "age_s": age},
        }
        integrated["more"] = integrated["more"] or more
        scheduled_run(
            store,
            "archive",
            ok=True,
            outcome="partial" if more else "ok",
            # The last complete check's beginning, in seconds: 0 where there is none.
            detail=f"{published.size}:{published.time or 0}:{behind}:"
            f"{0 if full is None else full.began // 1000}",
        )
        return integrated, why
    except Exception as error:
        # No credentials, S3 paths, organization names or exception messages enter a response.
        refused = isinstance(error, ArchiveRefused)
        scheduled_run(store, "archive", ok=False, detail="untrusted" if refused else "unavailable")
        integrated["alert"] = "log.untrusted" if refused else runner.FAILED
        integrated["more"] = True
        return integrated, "the independent archive could not be checked or brought up to date"
