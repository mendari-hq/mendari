# SPDX-License-Identifier: Apache-2.0
"""Six faults planted in the engine from test code (ADR-0031), for the simulator to catch.

Each is a patch of the engine made by a test and undone with it (`monkeypatch`): no branch of
`src/mendari/` knows of any of them, and none reads a setting. Each is the fault a slip in the
code it patches would be:

- `PF-1`, **no chain lock** (Postgres): an exclusive session's first statement takes no
  advisory lock, so two writers read the same head and chain after it.
- `PF-2`, **a review resolved twice**: the review reads its decision as awaiting review
  whatever the store holds, so a second review of a decision is taken.
- `PF-3`, **a held text released without a verdict**: a review that gives a held text no
  verdict releases it.
- `PF-4`, **a denied action released**: an action the reviewer refused while confirming the
  label is released.
- `PF-5`, **a workflow run's cap ignored**: a decision is automated whatever came before it in
  its run.
- `PF-6`, **a commit that failed is not said**: the session swallows the failure of its own
  commit, so the caller is answered and nothing was kept.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from typing import Any

import pytest

from mendari import AuditStore
from mendari.core import workflow_runs
from mendari.core.audit import _review
from mendari.core.audit._schema import VERDICTS
from mendari.core.db import Bounds, PostgresBackend, Session, SqliteBackend
from tests.sim.simulator import CommitFailed


def no_chain_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    begin = Bounds.begin

    def without_the_lock(
        self: Bounds,
        level: str,
        *,
        long: bool = False,
        lock_key: int | None = None,
        left: float | None = None,
    ) -> str:
        return begin(self, level, long=long, lock_key=None, left=left)

    monkeypatch.setattr(Bounds, "begin", without_the_lock)


def a_review_resolved_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    reviewing: ContextVar[bool] = ContextVar("planted_reviewing", default=False)
    resolve, one = AuditStore.resolve_review, Session.one

    def resolve_whatever_it_awaits(self: AuditStore, decision_id: str, **given: Any) -> Any:
        token = reviewing.set(True)
        try:
            return resolve(self, decision_id, **given)
        finally:
            reviewing.reset(token)

    def as_awaiting_review(self: Session, sql: str, params: Sequence[Any] = ()) -> Any:
        row = one(self, sql, params)
        if reviewing.get() and row is not None and sql.startswith("SELECT * FROM decisions d"):
            row = {**row, "review_status": "pending"}
        return row

    monkeypatch.setattr(AuditStore, "resolve_review", resolve_whatever_it_awaits)
    monkeypatch.setattr(Session, "one", as_awaiting_review)


def a_text_released_without_a_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    def released_unless_withheld(decision_id: str, held: Sequence[str], texts: Any) -> Any:
        given = texts if isinstance(texts, Mapping) else {}
        return {name: VERDICTS.get(str(given.get(name)), "released") for name in held}

    monkeypatch.setattr(_review, "_verdicts", released_unless_withheld)


def a_denied_action_released(monkeypatch: pytest.MonkeyPatch) -> None:
    resolution = _review._resolution

    def released_though_denied(
        override: bool | None, *, denied: bool, named: bool, by_name: bool
    ) -> dict[str, str]:
        if override is False and denied:
            return {"disposition": "released", "reason": "confirmed"}
        return resolution(override, denied=denied, named=named, by_name=by_name)

    monkeypatch.setattr(_review, "_resolution", released_though_denied)


def a_runs_cap_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workflow_runs, "caps", lambda found: ())


def a_failed_commit_not_said(monkeypatch: pytest.MonkeyPatch) -> None:
    def swallowing(session: Callable[..., Any]) -> Callable[..., Any]:
        @contextmanager
        def swallows(self: Any, *, exclusive: bool, long: bool = False) -> Iterator[Any]:
            entered = session(self, exclusive=exclusive, long=long)
            db = entered.__enter__()
            try:
                yield db
            except BaseException as error:
                if not entered.__exit__(type(error), error, error.__traceback__):
                    raise
            else:
                # The fault: its commit failed, and its caller goes on as if it was kept.
                with suppress(CommitFailed):
                    entered.__exit__(None, None, None)

        return swallows

    for backend in (SqliteBackend, PostgresBackend):
        monkeypatch.setattr(backend, "session", swallowing(backend.session))


PLANTED: dict[str, Callable[[pytest.MonkeyPatch], None]] = {
    "PF-1": no_chain_lock,
    "PF-2": a_review_resolved_twice,
    "PF-3": a_text_released_without_a_verdict,
    "PF-4": a_denied_action_released,
    "PF-5": a_runs_cap_ignored,
    "PF-6": a_failed_commit_not_said,
}
