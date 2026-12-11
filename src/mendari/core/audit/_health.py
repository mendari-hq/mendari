# SPDX-License-Identifier: Apache-2.0
"""What `/api/health` reads of the store for a principal that may read (`health_figures`):
the last purge, today's remote calls, the holds in force, today's usage of the caller and
its organization, and how far the log is behind the chain, in one snapshot. Read apart, they
took a connection each, and could each see the store as it was at a different moment."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from mendari.core import clock
from mendari.core.audit._base import _Base
from mendari.core.audit._governance import _holds
from mendari.core.audit._log import _log_lag
from mendari.core.audit._retention import _last_purge
from mendari.core.audit._usage import _calls_on, _org_used, _principal_used


@dataclass(frozen=True)
class HealthFigures:
    """The store's figures in health. `calls_today` and `principal_used` are None where they
    were not asked for."""

    last_purge: dict[str, Any] | None
    calls_today: int | None
    holds: int
    principal_used: int | None
    org_used: dict[str, int]
    log_lag: dict[str, int] | None = None


class _Health(_Base):
    def health_figures(
        self,
        *,
        org: str,
        usage_org: str,
        principal: str | None,
        calls_of: str | None,
        log_lag: bool = False,
    ) -> HealthFigures:
        """Health's figures, in one snapshot: the last purge; the calls counted today against
        `calls_of`'s daily budget (None: not asked); how many holds are in force for `org` (its
        own and the deployment's); what `principal` asked for today (None: not asked); and what
        `usage_org` used today, by metric; and, with `log_lag`, how far the log is behind
        (`_log._log_lag`, every organization's events: None where not asked). Today is one day
        for every figure: read once, it never falls on either side of midnight between two of
        them."""
        day = clock.today().isoformat()
        with self._db.snapshot() as db:
            return HealthFigures(
                last_purge=_last_purge(db),
                calls_today=None if calls_of is None else _calls_on(db, calls_of, day),
                holds=len(_holds(db, org)),
                principal_used=None if principal is None else _principal_used(db, principal, day),
                org_used=_org_used(db, usage_org, day),
                log_lag=_log_lag(db) if log_lag else None,
            )
