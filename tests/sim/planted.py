# SPDX-License-Identifier: Apache-2.0
"""Eleven faults planted in the engine from test code (ADR-0031): seven for the simulator to
catch, two of a decision's record in two round trips (ADR-0033) for its own tests to catch
(`tests/test_record_write.py`), one of a list of writes and one of an online action's start.

Each is a patch of the engine made by a test and undone with it (`monkeypatch`): no branch of
`src/mendari/` knows of any of them, and none reads a setting. Each is the fault a slip in the
code it patches would be:

- `PF-1`, **no chain lock** (Postgres): an exclusive session's first statement takes no
  advisory lock, so two writers read the same head and chain after it.
- `PF-2`, **a review resolved twice**: the review reads its decision (its opening's read) as
  awaiting review whatever the store holds, so a second review of a decision is taken.
- `PF-3`, **a held text released without a verdict**: a review that gives a held text no
  verdict releases it.
- `PF-4`, **a denied action released**: an action the reviewer refused while confirming the
  label is released.
- `PF-5`, **a workflow run's cap ignored**: a decision is automated whatever came before it in
  its run.
- `PF-6`, **a commit that failed is not said**: the session swallows the failure of its own
  commit, so the caller is answered and nothing was kept. A write sent with its commit
  (`Session.commit_with`, ADR-0038) commits inside its block: on SQLite the fault is the
  commit's own (`_commit`), on Postgres a write that returns no rows is said kept (a decision's
  record, which returns its row, is not reached there).
- `PF-9`, **a write past its stops** (ADR-0037, phase 1): a decision's record no longer
  checks, under the chain's lock, the stops its opening read found (`_stops_moved` finds
  none), so a hold committed after the decision read the holds is passed again, as in 0.3.0.
  Caught on the seed of the first hold fault (`decide beside holds`), which unchanged code
  passes.

The record's (`WRITE_FAULTS`), on Postgres:

- `PF-7`, **a cut write taken as kept**: a write cut once sent is answered as recorded without
  the look-up (`PostgresBackend.outcome`), whatever became of it.
- `PF-8`, **a chained row in a sibling statement**: the write's first chained row (the input
  hash key's epoch, or the decision's own) is sent in a statement of its own beside the others
  in the one `WITH`, which Postgres runs in no order it promises.

A list of writes' (`LIST_FAULTS`, ADR-0038 point 2), caught by `tests/test_write_kinds.py` on
both databases (PF-9 and PF-10 are E4's, `notes/plans/e4-retry-contract.md`):

- `PF-11`, **a count the opening got wrong**: each read of a converted session's opening misses
  its first row, so a write's expected count, taken from what the opening read, is one short
  of what it writes; the counts' check refuses the list before `COMMIT`, nothing kept.

An online action's start's (`START_FAULTS`, ADR-0037, phase 3), caught by
`tests/test_effect_receipts.py` on both databases:

- `PF-10`, **a start past its stops**: an online action automation released is started though
  the stops read with its decision under the chain's lock say a hold covers it
  (`decision._start_stopped` finds none). The start is answered, and the chain's order check
  finds it past the hold.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from typing import Any

import pytest

from mendari import AuditStore
from mendari.core import db as db_module
from mendari.core import decision, workflow_runs
from mendari.core.audit import _decisions, _review
from mendari.core.audit._schema import VERDICTS
from mendari.core.db import (
    Bounds,
    Insert,
    PostgresBackend,
    PostgresSession,
    Read,
    SqliteBackend,
)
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
        waits: int = 1,
    ) -> str:
        return begin(self, level, long=long, lock_key=None, left=left, waits=waits)

    monkeypatch.setattr(Bounds, "begin", without_the_lock)


def a_review_resolved_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    reviewing: ContextVar[bool] = ContextVar("planted_reviewing", default=False)
    resolve, parsed = AuditStore.resolve_review, _review._row

    def resolve_whatever_it_awaits(self: AuditStore, decision_id: str, **given: Any) -> Any:
        token = reviewing.set(True)
        try:
            return resolve(self, decision_id, **given)
        finally:
            reviewing.reset(token)

    def as_awaiting_review(row: Mapping[str, Any]) -> dict[str, Any]:
        # The decision its opening read (ADR-0038), as the review parses it.
        found = parsed(row)
        return {**found, "review_status": "pending"} if reviewing.get() else found

    monkeypatch.setattr(AuditStore, "resolve_review", resolve_whatever_it_awaits)
    monkeypatch.setattr(_review, "_row", as_awaiting_review)


def a_text_released_without_a_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    def released_unless_withheld(decision_id: str, held: Sequence[str], texts: Any) -> Any:
        given = texts if isinstance(texts, Mapping) else {}
        return {name: VERDICTS.get(str(given.get(name)), "released") for name in held}

    monkeypatch.setattr(_review, "_verdicts", released_unless_withheld)


def a_denied_action_released(monkeypatch: pytest.MonkeyPatch) -> None:
    resolution = _review._resolution

    def released_though_denied(
        override: bool | None, *, denied: bool, erased: bool, named: bool, by_name: bool
    ) -> dict[str, str]:
        if override is False and denied:
            return {"disposition": "released", "reason": "confirmed"}
        return resolution(override, denied=denied, erased=erased, named=named, by_name=by_name)

    monkeypatch.setattr(_review, "_resolution", released_though_denied)


def a_runs_cap_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workflow_runs, "caps", lambda found: ())


def a_failed_commit_not_said(monkeypatch: pytest.MonkeyPatch) -> None:
    def swallowing(session: Callable[..., Any]) -> Callable[..., Any]:
        @contextmanager
        def swallows(
            self: Any, *, exclusive: bool, long: bool = False, **given: Any
        ) -> Iterator[Any]:
            entered = session(self, exclusive=exclusive, long=long, **given)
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
    # A write sent with its commit (ADR-0038) commits inside its block: on SQLite its commit
    # is the module's (`_commit`), which swallows the failure and rolls back, so the write's
    # rows are answered as kept; on Postgres a write that answers no rows is said to have
    # committed (the failure comes before anything is sent).
    commit = db_module._commit

    def swallowed(connection: Any, timed: Any, session: db_module.Session | None = None) -> None:
        try:
            commit(connection, timed, session)
        except CommitFailed:
            connection.execute("ROLLBACK")

    monkeypatch.setattr(db_module, "_commit", swallowed)
    commit_with = PostgresSession.commit_with

    def said_kept(self: PostgresSession, inserts: Any, returning: str) -> Any:
        try:
            return commit_with(self, inserts, returning)
        except CommitFailed:
            if returning:
                raise
            self.connection.rollback()
            monkeypatch.setattr(self, "committed", True)  # its block's end commits nothing more
            return []

    monkeypatch.setattr(PostgresSession, "commit_with", said_kept)


def a_cut_write_taken_as_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    def committed(self: PostgresBackend, xid: str, pid: int) -> str:
        return "committed"  # the fault: never looked up

    monkeypatch.setattr(PostgresBackend, "outcome", committed)


def a_chained_row_in_a_sibling(monkeypatch: pytest.MonkeyPatch) -> None:
    commit_with = PostgresSession.commit_with

    def split(self: PostgresSession, inserts: Sequence[Insert], returning: str) -> Any:
        *siblings, main = inserts
        if main.table == "audit_events" and len(main.rows) > 1:
            # The fault: the first chained row in a statement of its own, a sibling.
            first = Insert(main.table, main.columns, main.rows[:1])
            rest = Insert(main.table, main.columns, main.rows[1:])
            inserts = (*siblings, first, rest)
        return commit_with(self, inserts, returning)

    monkeypatch.setattr(PostgresSession, "commit_with", split)


def a_write_past_its_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    def found_none(*given: Any, **named: Any) -> None:
        return None  # the fault: what the opening read found is never held against the write

    monkeypatch.setattr(_decisions, "_stops_moved", found_none)


PLANTED: dict[str, Callable[[pytest.MonkeyPatch], None]] = {
    "PF-1": no_chain_lock,
    "PF-2": a_review_resolved_twice,
    "PF-3": a_text_released_without_a_verdict,
    "PF-4": a_denied_action_released,
    "PF-5": a_runs_cap_ignored,
    "PF-6": a_failed_commit_not_said,
    "PF-9": a_write_past_its_stops,
}
# A decision's record's, caught by its own tests (`tests/test_record_write.py`), on Postgres.
WRITE_FAULTS: dict[str, Callable[[pytest.MonkeyPatch], None]] = {
    "PF-7": a_cut_write_taken_as_kept,
    "PF-8": a_chained_row_in_a_sibling,
}


def a_count_the_opening_got_wrong(monkeypatch: pytest.MonkeyPatch) -> None:
    def one_row_short(self: Read, kind: str, *, nowait: bool = True) -> str:
        every = "-1" if kind == "sqlite" else "ALL"
        return f"{self.sql} LIMIT {every} OFFSET 1"  # the fault: the opening's read misses a row

    monkeypatch.setattr(Read, "statement", one_row_short)


def a_start_past_its_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    def never_stopped(*given: Any, **named: Any) -> bool:
        return False  # the fault: what the lock's read of the stops found is never held to it

    monkeypatch.setattr(decision, "_start_stopped", never_stopped)


# An online action's start's, caught by `tests/test_effect_receipts.py`.
START_FAULTS: dict[str, Callable[[pytest.MonkeyPatch], None]] = {
    "PF-10": a_start_past_its_stops,
}
# A list of writes' (`Session.commit_with`), caught by `tests/test_write_kinds.py`.
LIST_FAULTS: dict[str, Callable[[pytest.MonkeyPatch], None]] = {
    "PF-11": a_count_the_opening_got_wrong,
}
